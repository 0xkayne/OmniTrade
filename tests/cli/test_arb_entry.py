"""Offline funding entrypoint bootstrapping and resource ownership regressions."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from typer.testing import CliRunner

from src.arbitrage.funding.monitor import FundingRateMonitor
from src.arbitrage.funding.position_manager import HedgedPositionManager
from src.cli import bootstrap
from src.cli.arbitrage import app
from src.coordinator.intent import Intent, IntentLeg
from src.exchange.factory import ExchangeFactory
from src.exchange.mock import MockExchange
from src.market.asset import Asset
from src.market.instrument import Instrument, NetworkType
from src.market.registry import InstrumentRegistry, instrument_to_row
from src.persistence.store import PersistenceStore


def _instrument(venue, network=NetworkType.TESTNET):
    return Instrument(venue, network, "perp", Asset("BTC"), Asset("USDT"), "BTC/USDT:USDT")


@pytest.mark.parametrize("seed_mixed_cache", [False, True])
async def test_scanner_loads_current_markets_on_first_launch_and_isolates_cached_networks(tmp_path, seed_mixed_cache):
    path, audit = tmp_path / "ledger.db", tmp_path / "audit"
    instruments = [_instrument("binance"), _instrument("hyperliquid")]
    if seed_mixed_cache:
        seed = PersistenceStore(path, audit)
        await seed.initialize()
        try:
            await seed.save_instrument_rows(
                [
                    instrument_to_row(inst)
                    for inst in [
                        *instruments,
                        *[replace(i, network=NetworkType.MAINNET) for i in instruments],
                        _instrument("disabled"),
                    ]
                ]
            )
        finally:
            await seed.close()
    exchanges = {inst.venue: MockExchange(inst.venue) for inst in instruments}
    for index, inst in enumerate(instruments):
        exchanges[inst.venue].set_markets([inst])
        exchanges[inst.venue].set_funding_rate(inst.venue_symbol, [0.0001, 0.0004][index])
    _, registry, store, cache, matcher, comparator = await bootstrap.build_arb_scanner(
        _exchanges=exchanges,
        sqlite_path=path,
        jsonl_dir=audit,
    )
    try:
        assert {i.instrument_key for i in registry.list_instruments()} == {i.instrument_key for i in instruments}
        assert len(matcher.find_pairs()) == 1
        monitor = FundingRateMonitor(registry, cache, matcher, comparator, HedgedPositionManager(store), store)
        spreads = await monitor.scan_once()
        assert len(spreads) == 1
        assert spreads[0].spread == pytest.approx(0.0003)
        assert len(await store.get_funding_history(venue="binance", symbol="BTC/USDT:USDT")) == 1
    finally:
        await bootstrap._close_resources(exchanges, store, cache)


@pytest.mark.parametrize("failure_stage", ["initialize", "load_markets"])
async def test_scanner_failure_closes_every_created_resource_once(monkeypatch, failure_stage):
    from src.persistence import store as store_module

    error = RuntimeError("failed assembly")
    exchanges = {
        "binance": SimpleNamespace(close=AsyncMock(side_effect=RuntimeError("close failed"))),
        "hyperliquid": SimpleNamespace(close=AsyncMock()),
    }
    store = SimpleNamespace(initialize=AsyncMock(), close=AsyncMock())
    load = AsyncMock()
    (store.initialize if failure_stage == "initialize" else load).side_effect = error
    monkeypatch.setattr(store_module, "PersistenceStore", MagicMock(return_value=store))
    monkeypatch.setattr(InstrumentRegistry, "load_all", load)
    with pytest.raises(RuntimeError) as caught:
        await bootstrap.build_arb_scanner(_exchanges=exchanges)
    assert caught.value is error
    for exchange in exchanges.values():
        exchange.close.assert_awaited_once()
    store.close.assert_awaited_once()


def _scanner_parts():
    exchanges = {venue: SimpleNamespace(close=AsyncMock()) for venue in ("binance", "hyperliquid")}
    return (
        exchanges,
        InstrumentRegistry(),
        SimpleNamespace(close=AsyncMock()),
        SimpleNamespace(close=AsyncMock()),
        None,
        SimpleNamespace(),
    )


def test_scan_error_preserved_when_one_adapter_close_fails(monkeypatch):
    parts = _scanner_parts()
    parts[0]["binance"].close.side_effect = RuntimeError("close failed")
    scan_error = ValueError("snapshot persistence failed")
    monkeypatch.setattr(bootstrap, "build_arb_scanner", AsyncMock(return_value=parts))
    monkeypatch.setattr(FundingRateMonitor, "scan_once", AsyncMock(side_effect=scan_error))
    result = CliRunner().invoke(app, ["funding", "scan", "--json"])
    assert result.exception is scan_error
    for exchange in parts[0].values():
        exchange.close.assert_awaited_once()
    parts[2].close.assert_awaited_once()
    parts[3].close.assert_awaited_once()


@pytest.mark.parametrize("command", ["positions", "history"])
@pytest.mark.parametrize("read_fails", [False, True])
def test_read_commands_close_store_and_render_existing_positions(monkeypatch, command, read_fails):
    store = SimpleNamespace(
        close=AsyncMock(),
        load_instruments_by_query=AsyncMock(return_value=[]),
        get_funding_history=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(bootstrap, "build_store", AsyncMock(return_value=store))
    position = SimpleNamespace(
        position_id="restored",
        pair=SimpleNamespace(base="BTC", venue_a="binance", venue_b="hyperliquid"),
        notional_per_leg=25.0,
        rate_at_open_a=0.0001,
        rate_at_open_b=0.0002,
        intent_open="open-1",
        status="OPEN",
    )
    positions = AsyncMock(return_value=[position])
    monkeypatch.setattr(HedgedPositionManager, "get_open_positions", positions)
    read_error = ValueError("read failed")
    if read_fails:
        (positions if command == "positions" else store.get_funding_history).side_effect = read_error
    args = ["funding", command, *(["BTC", "--json"] if command == "history" else [])]
    result = CliRunner().invoke(app, args)
    if read_fails:
        assert result.exception is read_error
    else:
        assert result.exit_code == 0, result.output
        if command == "positions":
            assert "restored" in result.output and "1 open position(s)" in result.output
    store.close.assert_awaited_once()


@pytest.mark.parametrize("failure_stage", ["store", "orchestrator"])
def test_canary_failed_build_closes_adapters_once_without_submission(monkeypatch, failure_stage):
    exchanges = {
        venue: SimpleNamespace(close=AsyncMock(), submit_order=AsyncMock()) for venue in ("arcus", "hyperliquid")
    }
    configs = {venue: {"account_id": "configured-account"} for venue in exchanges}
    monkeypatch.setattr("src.cli.arbitrage.load_exchange_configuration", lambda **kwargs: (configs, {}))
    monkeypatch.setattr(ExchangeFactory, "initialize_exchanges", AsyncMock(return_value=exchanges))
    store = SimpleNamespace(close=AsyncMock())
    build_store = AsyncMock(return_value=store)
    load = AsyncMock(side_effect=RuntimeError("registry unavailable"))
    if failure_stage == "store":
        build_store.side_effect = RuntimeError("store unavailable")
    monkeypatch.setattr(bootstrap, "build_store", build_store)
    monkeypatch.setattr(InstrumentRegistry, "load_all", load)
    result = CliRunner().invoke(app, ["spread", "testnet-canary", "--confirm", "TESTNET_CANARY"])
    assert result.exit_code != 0
    assert "unavailable" in result.output
    for exchange in exchanges.values():
        exchange.close.assert_awaited_once()
        exchange.submit_order.assert_not_awaited()
        if failure_stage == "orchestrator":
            assert exchange.execution_account_id == "configured-account"
    if failure_stage == "store":
        store.close.assert_not_awaited()
    else:
        store.close.assert_awaited_once()


@pytest.mark.parametrize("failure_stage", ["orchestrator", "runner"])
def test_funding_run_failed_build_preserves_resource_ownership(monkeypatch, failure_stage):
    parts = _scanner_parts()
    monkeypatch.setattr(bootstrap, "build_arb_scanner", AsyncMock(return_value=parts))
    error = ValueError("failed setup")
    if failure_stage == "orchestrator":
        monkeypatch.setattr(InstrumentRegistry, "load_all", AsyncMock(side_effect=error))
    else:

        async def close_orchestrator():
            await bootstrap._close_resources(parts[0], parts[2])

        orch = SimpleNamespace(
            quote_fetcher=None, get_position=AsyncMock(), close=AsyncMock(side_effect=close_orchestrator)
        )
        monkeypatch.setattr(bootstrap, "build_orchestrator", AsyncMock(return_value=orch))
        monkeypatch.setattr("src.arbitrage.funding.runner.AutoArbRunner", MagicMock(side_effect=error))
    result = CliRunner().invoke(app, ["funding", "run", "--dry-run"])
    assert result.exception is error
    for exchange in parts[0].values():
        exchange.close.assert_awaited_once()
    parts[2].close.assert_awaited_once()
    parts[3].close.assert_awaited_once()
    if failure_stage == "runner":
        orch.close.assert_awaited_once()


def test_recover_lists_manual_and_legacy_blockers_without_mutating_them(tmp_path, monkeypatch):
    path = tmp_path / "ledger.db"
    profile = tmp_path / "runtime.yaml"
    profile.write_text("database: ledger.db\naudit: audit\n")

    async def seed():
        store = PersistenceStore(path, tmp_path / "audit")
        await store.initialize()
        try:
            for cycle_id, status, managed in [
                ("legacy", "OPEN", False),
                ("manual", "MANUAL_REVIEW", False),
                ("managed", "RECOVERY", True),
                ("complete", "CLOSED", False),
                ("healthy", "OPEN", True),
                ("orphan-opening", "OPENING", True),
                ("orphan-closing", "CLOSING", True),
            ]:
                await store.create_arbitrage_cycle(
                    cycle_id=cycle_id,
                    base="BTC",
                    market_type="perp",
                    direction="buy_a_sell_b",
                    venue_buy="arcus",
                    venue_sell="hyperliquid",
                    symbol_buy="BTC-USD",
                    symbol_sell="BTC/USD:USDC",
                    target_qty_base=0.001,
                    status=status,
                    failure_reason="existing reason",
                    execution_context_json=json.dumps(
                        {
                            "managed_by": "coordinator",
                            "owner": "arbitrage.spread",
                            "task_id": cycle_id,
                            "open_intent_id": f"{cycle_id}:open",
                            "close_intent_id": f"{cycle_id}:close",
                        }
                    )
                    if managed
                    else None,
                )
            for cycle_id in ("healthy", "orphan-closing"):
                await store.create_intent(
                    Intent.from_legs(
                        [IntentLeg(_instrument("arcus"), "buy", quantity_native=0.001)],
                        owner="arbitrage.spread",
                        task_id=cycle_id,
                        intent_id=f"{cycle_id}:open",
                    ),
                    status="ALL_FILLED",
                )
            await store.create_arbitrage_cycle_leg(
                leg_id="old-leg",
                cycle_id="legacy",
                role="a:0",
                venue="arcus",
                symbol="BTC-USD",
                side="buy",
                target_qty_base=0.001,
                client_order_id="saved-client",
                venue_order_id="saved-order",
                status="UNKNOWN",
            )
            return await store.list_arbitrage_cycles(), await store.get_arbitrage_cycle_legs("legacy")
        finally:
            await store.close()

    before = asyncio.run(seed())
    initialize = AsyncMock(side_effect=AssertionError("inspection must not connect to exchanges"))
    monkeypatch.setattr(ExchangeFactory, "initialize_exchanges", initialize)
    result = CliRunner().invoke(app, ["--config", str(profile), "spread", "recover", "--json"])
    assert result.exit_code == 0, result.output
    rows = {row["cycle_id"]: row for row in json.loads(result.output)}
    assert set(rows) == {"legacy", "manual", "managed", "orphan-opening", "orphan-closing"}
    assert rows["legacy"]["saved_orders"][0]["client_order_id"] == "saved-client"
    assert rows["legacy"]["saved_orders"][0]["venue_order_id"] == "saved-order"
    assert json.loads(rows["managed"]["execution_context_json"])["open_intent_id"] == "managed:open"
    initialize.assert_not_awaited()

    async def read_after():
        store = PersistenceStore(path, tmp_path / "audit")
        await store.initialize()
        try:
            return await store.list_arbitrage_cycles(), await store.get_arbitrage_cycle_legs("legacy")
        finally:
            await store.close()

    assert asyncio.run(read_after()) == before
