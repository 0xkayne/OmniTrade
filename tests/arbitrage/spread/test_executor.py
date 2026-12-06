"""Spread business logic submits only shared L2 intents and never hedges itself."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.arbitrage.spread.executor import HedgedExecutor
from src.arbitrage.spread.models import ArbCycle, ArbPair
from src.exchange.mock import MockExchange
from src.exchange.order import OrderCapabilities
from src.market.asset import Asset
from src.market.instrument import Instrument, NetworkType
from src.persistence.store import PersistenceStore


def _cycle():
    a = Instrument("arcus", NetworkType.TESTNET, "perp", Asset("BTC"), Asset("USD"), "BTC-USD")
    b = Instrument("hyperliquid", NetworkType.TESTNET, "perp", Asset("BTC"), Asset("USDC"), "BTC/USDC:USDC")
    pair = ArbPair(
        "BTC", "perp", "arcus", a.venue_symbol, "hyperliquid", b.venue_symbol, instrument_a=a, instrument_b=b
    )
    return ArbCycle("cycle-1", pair, "buy_a_sell_b", 1)


@pytest.fixture
async def arb_store(tmp_path):
    store = PersistenceStore(tmp_path / "executor.db", tmp_path / "audit")
    await store.initialize()
    yield store
    await store.close()


def _executor(store, statuses=None):
    exchanges = {venue: MockExchange(venue) for venue in ("arcus", "hyperliquid")}
    for exchange in exchanges.values():
        exchange.submit_order = AsyncMock(side_effect=AssertionError("L3 must never submit orders"))
        exchange.cancel_order = AsyncMock(side_effect=AssertionError("L3 must never cancel orders"))
        exchange.fetch_order_snapshot = AsyncMock(side_effect=AssertionError("L3 must never confirm orders"))
    statuses = iter(statuses or ["ALL_FILLED", "ALL_FILLED"])
    inventories = {}
    intents = []

    async def submit(intent):
        intents.append(intent)
        status = next(statuses)
        if status == "ALL_FILLED":
            for leg in intent.legs:
                inventories[leg.instrument.venue] = (
                    0 if leg.position_effect == "close" else leg.quantity_native * (1 if leg.side == "buy" else -1)
                )
        elif status == "NEEDS_MANUAL" and intent.position_effect == "close":
            inventories["arcus"], inventories["hyperliquid"] = 0.7, 0
        return {
            "intent_id": intent.intent_id,
            "status": status,
            "legs": [
                {
                    "venue": leg.instrument.venue,
                    "leg_id": leg.leg_id,
                    "client_order_id": "client-" + leg.leg_id,
                    "filled_qty_native": str(leg.quantity_native),
                    "avg_price": leg.limit_price,
                    "status": "FILLED",
                    "fee_usd": 0,
                }
                for leg in intent.legs
            ],
        }

    kernel = SimpleNamespace(
        submit=AsyncMock(side_effect=submit),
        get_position=AsyncMock(
            side_effect=lambda owner, task, inst: {"qty_native": str(inventories.get(inst.venue, 0))}
        ),
    )
    executor = HedgedExecutor(
        exchanges, store, orchestrator=kernel, dry_run=False, execution_mode="testnet", testnet_confirmed=True
    )
    return executor, intents, inventories


@pytest.mark.asyncio
async def test_happy_path_uses_one_l2_request_per_phase_and_no_second_order_ledger(arb_store):
    executor, intents, _ = _executor(arb_store)
    opened = await executor.open_cycle(_cycle(), buy_price=100, sell_price=101)
    assert opened.status == "OPEN"
    closed = await executor.close_cycle(opened.cycle, buy_price=100, sell_price=101)
    assert closed.status == "CLOSED"
    assert len(intents) == 2
    assert intents[0].owner == "arbitrage.spread"
    assert intents[0].max_quote_age_ms == 5000.0
    assert intents[1].max_quote_age_ms == 5000.0
    assert [leg.position_effect for leg in intents[1].legs] == ["close", "close"]
    assert [leg.side for leg in intents[1].legs] == ["sell", "buy"]
    assert [leg.quantity_native for leg in intents[1].legs] == [1, 1]
    assert [leg.limit_price for leg in intents[0].legs] == [100, 101]
    row = await arb_store.get_arbitrage_cycle("cycle-1")
    assert row["status"] == "CLOSED"
    assert json.loads(row["execution_context_json"])["open_intent_id"] == intents[0].intent_id
    assert await arb_store.get_arbitrage_cycle_legs("cycle-1") == []


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_rejected_open_preserves_validation_failure_detail(arb_store):
    executor, intents, _ = _executor(arb_store)

    async def reject(intent):
        intents.append(intent)
        return {
            "status": "REJECTED",
            "reason": "Validation failed",
            "validation_failures": [
                {"venue": "hyperliquid", "reason": "requires a standard one-way, single-asset account"}
            ],
            "legs": [],
        }

    executor.orchestrator.submit = reject
    result = await executor.open_cycle(_cycle(), buy_price=100, sell_price=101)
    assert result.status == "REJECTED"
    assert "single-asset" in (result.error or "")


async def test_incomplete_open_compensated_by_l2_does_not_top_up_or_open(arb_store):
    executor, intents, _ = _executor(arb_store, ["ROLLED_BACK"])
    result = await executor.open_cycle(_cycle(), buy_price=100, sell_price=101)
    assert result.status == "ROLLED_BACK"
    assert result.cycle.status == "closed"
    assert len(intents) == 1
    assert (await arb_store.get_arbitrage_cycle("cycle-1"))["status"] == "CLOSED"


@pytest.mark.asyncio
async def test_partial_close_preserves_reduced_inventory_and_requires_recovery(arb_store):
    executor, intents, _ = _executor(arb_store, ["ALL_FILLED", "NEEDS_MANUAL"])
    opened = await executor.open_cycle(_cycle(), buy_price=100, sell_price=101)
    closed = await executor.close_cycle(opened.cycle, buy_price=100, sell_price=101)
    assert closed.status == "RECOVERY"
    assert (closed.cycle.filled_qty_a, closed.cycle.filled_qty_b) == (0.7, 0)
    assert len(intents) == 2


@pytest.mark.asyncio
async def test_unknown_result_and_duplicate_cycle_never_resubmit(arb_store):
    executor, intents, _ = _executor(arb_store, ["NEEDS_MANUAL"])
    first = await executor.open_cycle(_cycle(), buy_price=100, sell_price=101)
    second = await executor.open_cycle(_cycle(), buy_price=100, sell_price=101)
    assert first.status == second.status == "RECOVERY"
    assert len(intents) == 1


@pytest.mark.asyncio
async def test_failed_preflight_does_not_become_open(arb_store):
    executor, intents, _ = _executor(arb_store, ["REJECTED"])
    result = await executor.open_cycle(_cycle(), buy_price=100, sell_price=101)
    assert result.status == "REJECTED"
    assert result.cycle.status == "rejected"
    assert len(intents) == 1


@pytest.mark.asyncio
async def test_close_uses_owned_inventory_not_stale_cycle_target(arb_store):
    executor, intents, inventory = _executor(arb_store)
    opened = await executor.open_cycle(_cycle(), buy_price=100, sell_price=101)
    inventory.update(arcus=0.4, hyperliquid=-0.4)
    await executor.close_cycle(opened.cycle, buy_price=100, sell_price=101)
    assert [leg.quantity_native for leg in intents[1].legs] == [0.4, 0.4]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["mainnet", "confirmation", "network", "metadata", "ioc", "store", "kernel"])
async def test_testnet_gates_run_before_l2_submission(arb_store, fault):
    executor, intents, _ = _executor(arb_store)
    cycle = _cycle()
    if fault == "mainnet":
        executor.execution_mode = "mainnet"
    elif fault == "confirmation":
        executor.testnet_confirmed = False
    elif fault == "network":
        cycle.pair = replace(cycle.pair, instrument_a=replace(cycle.pair.instrument_a, network=NetworkType.MAINNET))
    elif fault == "metadata":
        cycle.pair = replace(cycle.pair, instrument_a=None)
    elif fault == "ioc":
        executor.exchanges["arcus"].order_capabilities = lambda instrument: OrderCapabilities(True, ("GTC",))
    elif fault == "store":
        executor.store = None
    else:
        executor.orchestrator = None
    result = await executor.open_cycle(cycle, buy_price=100, sell_price=101)
    assert result.status == "REJECTED"
    assert intents == []


@pytest.mark.asyncio
async def test_offline_requires_mock_adapters_even_with_injected_kernel(arb_store):
    executor, intents, _ = _executor(arb_store)
    executor.execution_mode, executor.simulate = "offline", True
    executor.exchanges["arcus"] = SimpleNamespace(network_type=NetworkType.TESTNET)
    result = await executor.open_cycle(_cycle(), buy_price=100, sell_price=101)
    assert result.status == "REJECTED"
    assert "MockExchange" in result.error
    assert intents == []


@pytest.mark.asyncio
async def test_dry_run_never_uses_l2_or_exchange(arb_store):
    executor, intents, _ = _executor(arb_store)
    executor.dry_run = True
    result = await executor.open_cycle(_cycle(), buy_price=100, sell_price=101)
    assert result.status == "DRY_RUN"
    assert intents == []


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["open", "close"])
async def test_cancel_after_l2_success_leaves_durable_recovery_block(arb_store, phase):
    executor, intents, _ = _executor(arb_store)
    cycle = _cycle()
    if phase == "close":
        cycle = (await executor.open_cycle(cycle, buy_price=100, sell_price=101)).cycle
        executor.verify_flat_on_close = True
        executor._verify_closed_accounts = AsyncMock(side_effect=asyncio.CancelledError)
        call = executor.close_cycle
    else:
        executor.orchestrator.get_position = AsyncMock(side_effect=asyncio.CancelledError)
        call = executor.open_cycle
    with pytest.raises(asyncio.CancelledError):
        await call(cycle, buy_price=100, sell_price=101)
    assert len(intents) == (2 if phase == "close" else 1)
    blockers = await arb_store.list_execution_blocking_arbitrage_cycles()
    assert [(row["cycle_id"], row["status"]) for row in blockers] == [(cycle.cycle_id, "RECOVERY")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,inventory",
    [
        ("ROLLED_BACK", {"qty_native": "0.1"}),
        ("ROLLED_BACK", {"qty_native": "0", "uncertain": True}),
        ("ALL_FILLED", {"qty_native": "1", "pending_intent_id": "unresolved"}),
        ("ALL_FILLED", {"qty_native": "1"}),  # Same-sign quantities are not a hedge.
    ],
)
async def test_l2_success_does_not_clear_inconsistent_or_unknown_inventory(arb_store, status, inventory):
    executor, intents, _ = _executor(arb_store, [status])
    executor.orchestrator.get_position = AsyncMock(return_value=inventory)
    result = await executor.open_cycle(_cycle(), buy_price=100, sell_price=101)
    assert result.status == "RECOVERY"
    assert result.cycle.status == "recovery"
    assert len(intents) == 1
    assert (await arb_store.list_execution_blocking_arbitrage_cycles())[0]["status"] == "RECOVERY"
