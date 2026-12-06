"""Shared wiring for the crash-recovery scenarios, used by both the parent test and the worker."""

from __future__ import annotations

from pathlib import Path

from src.coordinator.orchestrator import Orchestrator
from src.market.quote_fetcher import QuoteFetcher
from src.market.registry import InstrumentRegistry
from src.persistence.store import PersistenceStore
from tests.coordinator.conftest import make_btc_usdc_spot, make_btc_usdt_spot
from tests.coordinator.fault_injection.venue import DurableVenue, crash_here

INTENT_ID = "crash-intent"
STORE_CHECKPOINTS = ("after_pending_send_row", "after_venue_ack_recorded")


def instruments():
    return [make_btc_usdt_spot("binance"), make_btc_usdc_spot("binance")]


def seed_venue(state_path: Path) -> None:
    venue = DurableVenue(state_path)
    venue.set_markets(instruments())
    venue.set_orderbook("BTCUSDT", [[49999, 10], [49990, 20]], [[50001, 10], [50010, 20]])
    venue.set_orderbook("BTCUSDC", [[49998, 10], [49980, 20]], [[50002, 10], [50020, 20]])
    venue.set_balance("USDT", 100_000.0)
    venue.set_balance("USDC", 100_000.0)
    venue.save()


class Stack:
    def __init__(self, store: PersistenceStore, venue: DurableVenue, orchestrator: Orchestrator):
        self.store = store
        self.venue = venue
        self.orchestrator = orchestrator

    async def close(self) -> None:
        await self.store.close()


async def build_stack(database: Path, venue_state: Path, crash_point: str | None = None) -> Stack:
    store = PersistenceStore(database, database.parent / "jsonl")
    await store.initialize()
    if crash_point in STORE_CHECKPOINTS:
        install_store_checkpoints(store, crash_point)
    venue = DurableVenue(venue_state, crash_point)
    venue.set_markets(instruments())
    registry = InstrumentRegistry()
    for instrument in instruments():
        registry.add(instrument)
    orchestrator = Orchestrator(
        registry, QuoteFetcher({"binance": venue}), {"binance": venue}, store, use_websocket=False
    )
    return Stack(store, venue, orchestrator)


def install_store_checkpoints(store: PersistenceStore, point: str) -> None:
    create_row = store.create_order_row
    update_row = store.update_order_row
    acknowledged = False

    async def create_order_row(*args, **kwargs):
        result = await create_row(*args, **kwargs)
        crash_here("after_pending_send_row", point)
        return result

    async def update_order_row(client_order_id, status, *args, **kwargs):
        nonlocal acknowledged
        result = await update_row(client_order_id, status, *args, **kwargs)
        if status != "UNKNOWN" and not acknowledged:
            acknowledged = True
            crash_here("after_venue_ack_recorded", point)
        return result

    store.create_order_row = create_order_row
    store.update_order_row = update_order_row
