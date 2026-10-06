"""Functional callers share one durable execution contract and owned inventory."""

import json
from dataclasses import asdict, replace
from decimal import Decimal

import pytest

from src.coordinator.intent import Intent, IntentLeg
from src.coordinator.orchestrator import Orchestrator, cancel_pending_intent
from src.persistence.store import PersistenceStore


@pytest.fixture
async def owned(sample_registry, quote_fetcher, fake_exchanges, fake_store, btc_usdt_binance):
    exchange = fake_exchanges["binance"]
    exchange.set_markets([btc_usdt_binance])
    exchange.set_balance("BTC", 2.0)
    orch = Orchestrator(sample_registry, quote_fetcher, fake_exchanges, fake_store, use_websocket=False)
    return orch, exchange, btc_usdt_binance


def request(instrument, *, side="buy", qty=None, notional=None, task="a", intent_id="", run="first"):
    return Intent.from_legs(
        [
            IntentLeg(
                instrument,
                side,
                quantity_native=qty,
                notional_usd=notional,
                position_effect="close" if side == "sell" else "open",
            )
        ],
        owner="quant",
        task_id=task,
        run_id=run,
        intent_id=intent_id,
    )


async def test_cancel_pending_publishes_result_and_releases_only_request_marker(owned):
    from src.coordinator.inventory import execution_resource_key

    orch, exchange, instrument = owned
    pending = request(instrument, qty=0.01, intent_id="cancel-before-send")
    await orch.store.create_intent(pending, status="VALIDATED")
    resource_key = execution_resource_key(exchange, instrument)
    claim = {
        "resource_key": resource_key,
        "owner": "quant",
        "task_id": "a",
        "qty_native": "0",
        "cost_usd": "0",
        "dust_qty_native": "0",
        "dust_cost_usd": "0",
        "pending_intent_id": pending.intent_id,
    }
    await orch.store.reserve_execution_inventory([claim])
    result = await cancel_pending_intent(orch.store, pending.intent_id)
    assert result["status"] == "REJECTED"
    assert await orch.query(pending.intent_id) == result
    assert (await orch.store.get_execution_inventory(resource_key))["pending_intent_id"] is None
    assert not exchange.create_order_calls
    duplicate = await cancel_pending_intent(orch.store, pending.intent_id)
    assert duplicate["is_duplicate"]
    assert duplicate["completed_at"] == result["completed_at"]
    assert (await orch.submit(request(instrument, qty=0.01, task="b")))["status"] == "ALL_FILLED"


async def test_pending_cancellation_rejects_possible_live_orders(owned):
    orch, exchange, instrument = owned
    pending = request(instrument, qty=0.01, intent_id="already-executing")
    await orch.store.create_intent(pending, status="EXECUTING")
    with pytest.raises(ValueError, match="may have live orders"):
        await cancel_pending_intent(orch.store, pending.intent_id)
    assert (await orch.store.get_intent(pending.intent_id)).status == "EXECUTING"
    assert not exchange.create_order_calls


@pytest.mark.parametrize("status", ["OPENING", "CLOSING"])
async def test_orphan_spread_phase_blocks_unrelated_l3_admission(owned, status):
    orch, exchange, instrument = owned
    await orch.store.create_arbitrage_cycle(
        cycle_id="interrupted",
        base="BTC",
        market_type="perp",
        direction="buy_a_sell_b",
        venue_buy="arcus",
        venue_sell="hyperliquid",
        symbol_buy="BTC-USD",
        symbol_sell="BTC/USDC:USDC",
        target_qty_base=0.001,
        status=status,
        execution_context_json=json.dumps(
            {
                "managed_by": "coordinator",
                "owner": "arbitrage.spread",
                "task_id": "interrupted",
                "open_intent_id": "interrupted:open",
                "close_intent_id": "interrupted:close",
            }
        ),
    )
    if status == "CLOSING":
        opening = request(instrument, qty=0.01, task="interrupted", intent_id="interrupted:open")
        opening.owner = "arbitrage.spread"
        await orch.store.create_intent(opening, status="ALL_FILLED")
    result = await orch.submit(request(instrument, qty=0.01, intent_id="quant-new"))
    assert result["status"] == "REJECTED"
    assert f"interrupted ({status}) requires recovery" in result["reason"]
    assert await orch.store.get_intent("quant-new") is None
    assert not exchange.create_order_calls


async def test_explicit_spot_roundtrip_preserves_external_inventory_and_replays(owned):
    orch, exchange, instrument = owned
    opening = request(instrument, qty=0.01, intent_id="open")
    result = await orch.submit(opening)
    assert result["status"] == "ALL_FILLED", result
    assert Decimal((await orch.get_position("quant", "a", instrument))["qty_native"]) == Decimal("0.01")
    restored = Intent(**json.loads(json.dumps(asdict(opening), default=lambda value: value.value)))
    duplicate = await orch.submit(restored)
    assert duplicate["legs"] == result["legs"]
    assert len(exchange.create_order_calls) == 1
    close = await orch.submit(request(instrument, side="sell", qty=0.01, intent_id="close"))
    assert close["status"] == "ALL_FILLED", close
    assert exchange.create_order_calls[-1]["params"].get("reduceOnly") is None
    assert (await exchange.fetch_balance())["total"]["BTC"] == pytest.approx(2)
    assert float((await orch.get_position("quant", "a", instrument))["qty_native"]) == pytest.approx(0)
    assert await orch.query("close") == close


async def test_completion_timestamp_replays_and_legacy_query_uses_saved_terminal_time(owned):
    orch, exchange, instrument = owned
    intent = request(instrument, qty=0.01, intent_id="completion-time")
    result = await orch.submit(intent)
    assert result["completed_at"] == (await orch.store.get_intent(intent.intent_id)).updated_at
    assert (await orch.query(intent.intent_id))["completed_at"] == result["completed_at"]
    assert (await orch.submit(intent))["completed_at"] == result["completed_at"]
    assert (await orch.recover(intent.intent_id))["completed_at"] == result["completed_at"]
    assert len(exchange.create_order_calls) == 1

    historical = dict(result)
    historical.pop("completed_at")
    await orch.store._db.execute(
        "UPDATE execution_results SET result_json=? WHERE intent_id=?", (json.dumps(historical), intent.intent_id)
    )
    await orch.store._db.execute(
        "UPDATE intents SET updated_at='2020-01-02 03:04:05' WHERE intent_id=?", (intent.intent_id,)
    )
    await orch.store._db.commit()
    assert (await orch.query(intent.intent_id))["completed_at"] == "2020-01-02T03:04:05+00:00"
    assert (await orch.recover(intent.intent_id))["completed_at"] == "2020-01-02T03:04:05+00:00"
    assert (await orch.store.get_intent(intent.intent_id)).updated_at == "2020-01-02 03:04:05"
    assert len(exchange.create_order_calls) == 1


async def test_owner_survives_new_run_and_other_tasks_cannot_sell(owned):
    orch, exchange, instrument = owned
    assert (await orch.submit(request(instrument, qty=0.01)))["status"] == "ALL_FILLED"
    rejected = await orch.submit(request(instrument, side="sell", qty=0.01, task="b"))
    assert rejected["status"] == "REJECTED"
    assert len(exchange.create_order_calls) == 1
    assert (await orch.submit(request(instrument, side="sell", qty=0.01, run="restart")))["status"] == "ALL_FILLED"


async def test_managed_legacy_spot_sell_open_rejects_before_any_send(owned):
    orch, exchange, _ = owned
    intent = Intent(
        intent_id="",
        quote_preference=["USDT"],
        order_type="market",
        base="BTC",
        product="spot",
        side="sell",
        total_notional_usd=500,
        split={"binance": 1},
    )
    intent.owner, intent.task_id = "strategy.onefill", "onefill"
    result = await orch.submit(intent)
    assert result["status"] == "REJECTED", result
    assert "explicit owned-inventory close" in result["reason"]
    assert not exchange.create_order_calls


@pytest.mark.parametrize("reserve_fee", [False, True])
async def test_managed_legacy_explicit_spot_close_preserves_ownership(owned, monkeypatch, reserve_fee):
    orch, exchange, instrument = owned
    assert (await orch.submit(request(instrument, qty=0.01)))["status"] == "ALL_FILLED"
    previous = exchange.order_capabilities
    monkeypatch.setattr(
        exchange, "order_capabilities", lambda inst: replace(previous(inst), spot_sell_fee_in_base=reserve_fee)
    )
    intent = Intent(
        intent_id="",
        quote_preference=["USDT"],
        order_type="market",
        base="BTC",
        product="spot",
        side="sell",
        total_notional_usd=500,
        quantity_native=0.01,
        split={"binance": 1},
        position_effect="close",
    )
    intent.owner, intent.task_id = "quant", "a"
    result = await orch.submit(intent)
    assert result["status"] == ("ROLLED_BACK_FAILED" if reserve_fee else "ALL_FILLED"), result
    if reserve_fee:
        assert result["reason"] == "spot close left a tradable requested quantity"
        position = await orch.get_position("quant", "a", instrument)
        assert Decimal(position["qty_native"]) == Decimal(".00001")
        assert Decimal(position["dust_qty_native"]) == 0
    assert exchange.create_order_calls[-1]["params"].get("reduceOnly") is None
    assert exchange.create_order_calls[-1]["amount"] <= 0.01 / (1 + instrument.taker_fee_rate * reserve_fee)
    assert (await exchange.fetch_balance())["total"]["BTC"] >= 2 - 1e-12


async def test_rejected_and_preview_requests_do_not_claim_inventory(owned):
    orch, exchange, instrument = owned
    assert (await orch.submit(request(instrument, qty=0.01), dry_run=True))["status"] == "DRY_RUN"
    assert await orch.get_position("quant", "a", instrument) is None
    exchange.set_balance("USDT", 0)
    exchange.invalidate_balance_cache()
    assert (await orch.submit(request(instrument, qty=0.01)))["status"] == "REJECTED"
    assert await orch.get_position("quant", "a", instrument) is None


async def test_preview_does_not_consume_real_execution_admission(owned):
    from src.coordinator.risk import RiskValidator

    orch, exchange, instrument = owned
    orch._risk_validator = RiskValidator(orch.store, {"rate_limit": {"max_orders": 1, "window_seconds": 60}})
    for _ in range(2):
        preview = await orch.submit(request(instrument, qty=0.01), dry_run=True)
        assert preview["status"] == "DRY_RUN"
        assert preview["risk_failures"] == []
    assert not exchange.create_order_calls
    assert (await orch.submit(request(instrument, qty=0.01)))["status"] == "ALL_FILLED"
    preview = await orch.submit(request(instrument, qty=0.01), dry_run=True)
    assert any("rate limit" in reason for reason in preview["risk_failures"])
    assert (await orch.submit(request(instrument, qty=0.01)))["status"] == "REJECTED"


async def test_spot_exposure_tracks_owned_inventory_including_dust_not_history(owned):
    from src.coordinator.risk import RiskValidator

    orch, _, instrument = owned
    orch._risk_validator = RiskValidator(orch.store, {"max_venue_exposure_usd": 750})
    assert (await orch.submit(request(instrument, qty=0.01)))["status"] == "ALL_FILLED"
    assert await orch.store.get_venue_exposure("binance", "spot") == pytest.approx(500, abs=0.01)
    assert (await orch.submit(request(instrument, qty=0.01)))["status"] == "REJECTED"
    # Existing inventory JSON may predate explicit venue/product metadata.
    await orch.store._db.execute(
        "UPDATE execution_inventory SET data_json=json_remove(data_json, '$.venue', '$.market_type')"
    )
    await orch.store._db.commit()
    assert await orch.store.get_venue_exposure("binance", "spot") == pytest.approx(500, abs=0.01)
    assert await orch.store.get_venue_exposure("binance", "perp") == 0
    assert (await orch.submit(request(instrument, side="sell", qty=0.01)))["status"] == "ALL_FILLED"
    assert await orch.store.get_venue_exposure("binance", "spot") == 0
    assert (await orch.submit(request(instrument, qty=0.01)))["status"] == "ALL_FILLED"


async def test_flat_task_can_reestablish_external_balance_baseline(owned):
    orch, exchange, instrument = owned
    assert (await orch.submit(request(instrument, qty=0.01)))["status"] == "ALL_FILLED"
    assert (await orch.submit(request(instrument, side="sell", qty=0.01)))["status"] == "ALL_FILLED"
    exchange.set_balance("BTC", 3.0)
    assert (await orch.submit(request(instrument, qty=0.01)))["status"] == "ALL_FILLED"
    position = await orch.get_position("quant", "a", instrument)
    assert Decimal(position["external_baseline"]) == 3
    assert Decimal(position["qty_native"]) == Decimal("0.01")


async def test_base_fee_becomes_owned_dust_without_consuming_external_inventory(owned):
    orch, exchange, instrument = owned
    exchange.inject_next_order_result(
        instrument.venue_symbol,
        {
            "id": "net-buy",
            "status": "closed",
            "filled": 0.01,
            "average": 50000,
            "fee": {"cost": 0.000001, "currency": "BTC"},
        },
    )
    opened = await orch.submit(request(instrument, qty=0.01))
    assert opened["status"] == "ALL_FILLED", opened
    position = await orch.get_position("quant", "a", instrument)
    assert Decimal(position["qty_native"]) == Decimal(".009999")
    closed = await orch.submit(request(instrument, side="sell", qty=0.009999))
    assert closed["status"] == "RESIDUAL_DUST", closed
    position = await orch.get_position("quant", "a", instrument)
    assert Decimal(position["qty_native"]) == 0
    assert Decimal(position["dust_qty_native"]) == Decimal(".000009")
    assert await orch.store.get_venue_exposure("binance", "spot") == pytest.approx(0.45)
    assert (await exchange.fetch_balance())["total"]["BTC"] == pytest.approx(2.000009)
    assert (await orch.submit(request(instrument, qty=0.01, task="b")))["status"] == "REJECTED"
    assert (await orch.submit(request(instrument, qty=0.01)))["status"] == "ALL_FILLED"


async def test_price_protection_violation_cannot_be_disguised_as_dust(owned):
    orch, exchange, instrument = owned
    assert (await orch.submit(request(instrument, qty=0.01)))["status"] == "ALL_FILLED"
    exchange.inject_next_order_result(
        instrument.venue_symbol,
        {
            "id": "bad-close",
            "status": "closed",
            "filled": 0.009999,
            "average": 100,
            "fee": {"cost": 0, "currency": "USDT"},
        },
    )
    result = await orch.submit(request(instrument, side="sell", qty=0.01))
    assert result["status"] == "ROLLED_BACK_FAILED", result


def test_request_rejects_unsupported_leg_topologies(btc_usdt_binance):
    leg = IntentLeg(btc_usdt_binance, "buy", quantity_native=0.01)
    with pytest.raises(ValueError, match="same-venue"):
        Intent.from_legs([leg, replace(leg)], owner="quant", task_id="a")
    with pytest.raises(ValueError, match="exactly one"):
        IntentLeg(btc_usdt_binance, "buy", quantity_native=0.01, notional_usd=500)


async def test_rate_limit_is_shared_by_store_connections(tmp_path):
    first = PersistenceStore(tmp_path / "execution.db", tmp_path / "logs")
    second = PersistenceStore(tmp_path / "execution.db", tmp_path / "logs")
    await first.initialize()
    await second.initialize()
    try:
        async with first.execution_lock():
            assert await first.record_execution_admission(1, 60)
        async with second.execution_lock():
            assert not await second.record_execution_admission(1, 60)
    finally:
        await first.close()
        await second.close()


async def test_restart_after_inventory_publication_crash_reuses_order_ids(owned, monkeypatch):
    orch, exchange, instrument = owned
    opening = request(instrument, qty=0.01, intent_id="crash-open")
    original_finish = orch._inventory.finish

    async def crash(*args):
        raise RuntimeError("simulated inventory publication crash")

    monkeypatch.setattr(orch._inventory, "finish", crash)
    with pytest.raises(RuntimeError, match="publication crash"):
        await orch.submit(opening)
    assert (await orch.store.get_intent(opening.intent_id)).status == "EXECUTING"
    assert len(exchange.create_order_calls) == 1
    monkeypatch.setattr(orch._inventory, "finish", original_finish)
    restored = await orch.recover(opening.intent_id)
    assert restored["status"] == "ROLLED_BACK", restored
    assert len(exchange.create_order_calls) == 2
    assert float((await orch.get_position("quant", "a", instrument))["qty_native"]) == 0
    again = await orch.recover(opening.intent_id)
    assert again["status"] == "ROLLED_BACK"
    assert len(exchange.create_order_calls) == 2


async def test_spot_wholly_untradeable_close_records_dust_without_any_sale(owned):
    orch, exchange, instrument = owned
    assert (await orch.submit(request(instrument, qty=0.01)))["status"] == "ALL_FILLED"
    instrument = replace(instrument, min_notional=1000)
    orch.registry.add(instrument)
    exchange.set_markets([instrument])
    before = len(exchange.create_order_calls)
    result = await orch.submit(request(instrument, side="sell", qty=0.01))
    assert result["status"] == "RESIDUAL_DUST", result
    assert len(exchange.create_order_calls) == before
    assert Decimal((await orch.get_position("quant", "a", instrument))["dust_qty_native"]) == Decimal(".01")


async def test_compensation_dust_keeps_global_block(owned):
    orch, exchange, instrument = owned
    exchange.inject_next_order_result(
        instrument.venue_symbol,
        {
            "id": "partial-with-base-fee",
            "status": "canceled",
            "filled": 0.005,
            "average": 50000,
            "fee": {"cost": 0.000001, "currency": "BTC"},
        },
    )
    result = await orch.submit(request(instrument, qty=0.01))
    assert result["status"] == "ROLLED_BACK_FAILED", result
    position = await orch.get_position("quant", "a", instrument)
    assert Decimal(position["dust_qty_native"]) == 0
    assert Decimal(position["qty_native"]) > 0
    assert Decimal(position["cost_usd"]) == Decimal(position["qty_native"]) * Decimal("50000")
    assert (await orch.submit(request(instrument, qty=0.01)))["status"] == "REJECTED"


async def test_explicit_perpetual_legs_keep_matched_native_inventory(
    sample_registry, quote_fetcher, fake_exchanges, fake_store
):
    from tests.coordinator.conftest import make_btc_usdt_perp

    instruments = [make_btc_usdt_perp(venue) for venue in fake_exchanges]
    for instrument in instruments:
        sample_registry.add(instrument)
        exchange = fake_exchanges[instrument.venue]
        exchange.set_markets([instrument])
        exchange.set_position(instrument.venue_symbol, 0)
        exchange.set_orderbook(instrument.venue_symbol, [[49999, 10]], [[50001, 10]])
    orch = Orchestrator(sample_registry, quote_fetcher, fake_exchanges, fake_store, use_websocket=False)
    opening = Intent.from_legs(
        [
            IntentLeg(instruments[0], "buy", quantity_native=0.01),
            IntentLeg(instruments[1], "sell", quantity_native=0.01),
        ],
        owner="arbitrage",
        task_id="matched",
    )
    result = await orch.submit(opening)
    assert result["status"] == "ALL_FILLED", result
    for instrument, expected in zip(instruments, [0.01, -0.01], strict=True):
        assert float((await orch.get_position("arbitrage", "matched", instrument))["qty_native"]) == pytest.approx(
            expected
        )
    close = Intent.from_legs(
        [
            IntentLeg(instruments[0], "sell", quantity_native=0.01, position_effect="close"),
            IntentLeg(instruments[1], "buy", quantity_native=0.01, position_effect="close"),
        ],
        owner="arbitrage",
        task_id="matched",
    )
    result = await orch.submit(close)
    assert result["status"] == "ALL_FILLED", result
    for instrument in instruments:
        assert float((await orch.get_position("arbitrage", "matched", instrument))["qty_native"]) == 0


async def test_base_charged_sell_fee_uses_only_owned_inventory(owned, monkeypatch):
    orch, exchange, instrument = owned
    assert (await orch.submit(request(instrument, qty=0.01)))["status"] == "ALL_FILLED"
    previous = exchange.order_capabilities
    monkeypatch.setattr(
        exchange, "order_capabilities", lambda inst: replace(previous(inst), spot_sell_fee_in_base=True)
    )
    qty = 0.00999
    exchange.inject_next_order_result(
        instrument.venue_symbol,
        {
            "id": "base-fee-sell",
            "status": "closed",
            "filled": qty,
            "average": 50000,
            "fee": {"cost": qty * instrument.taker_fee_rate, "currency": "BTC"},
        },
    )
    closed = await orch.submit(request(instrument, side="sell", qty=0.01))
    assert closed["status"] == "RESIDUAL_DUST", closed
    amount = exchange.create_order_calls[-1]["amount"]
    assert amount <= 0.01 / (1 + instrument.taker_fee_rate)
    assert (await exchange.fetch_balance())["total"]["BTC"] >= 2
    position = await orch.get_position("quant", "a", instrument)
    assert Decimal(position["qty_native"]) == 0
    assert float(position["dust_qty_native"]) == pytest.approx(0.00000001, abs=1e-20)


async def test_spot_sale_pnl_uses_net_inventory_basis_without_fee_double_counting(owned):
    import time

    orch, exchange, instrument = owned
    timestamp = int(time.time() * 1000)
    exchange.inject_next_order_result(
        instrument.venue_symbol,
        {
            "id": "basis-buy",
            "status": "closed",
            "filled": 0.01,
            "average": 50000,
            "fee": {"cost": 0.000001, "currency": "BTC"},
            "trades": [
                {
                    "id": "b1",
                    "timestamp": timestamp,
                    "price": 50000,
                    "amount": 0.01,
                    "fee": {"cost": 0.000001, "currency": "BTC"},
                }
            ],
        },
    )
    assert (await orch.submit(request(instrument, qty=0.01)))["status"] == "ALL_FILLED"
    exchange.set_orderbook(instrument.venue_symbol, [[59999, 10]], [[60001, 10]])
    exchange.inject_next_order_result(
        instrument.venue_symbol,
        {
            "id": "basis-sell",
            "status": "closed",
            "filled": 0.00999,
            "average": 60000,
            "fee": {"cost": 0.6, "currency": "USDT"},
            "trades": [
                {
                    "id": "s1",
                    "timestamp": timestamp + 1,
                    "price": 60000,
                    "amount": 0.00999,
                    "fee": {"cost": 0.6, "currency": "USDT"},
                }
            ],
        },
    )
    result = await orch.submit(request(instrument, side="sell", qty=0.009999))
    assert result["status"] == "RESIDUAL_DUST", result
    assert await orch.store.has_incomplete_order_accounting() is False
    assert await orch.store.get_daily_pnl() == pytest.approx(99.9 - 0.05 - 0.6)
    position = await orch.get_position("quant", "a", instrument)
    assert float(position["cost_usd"]) == pytest.approx(0)
    assert float(position["dust_cost_usd"]) == pytest.approx(0.45)


async def test_caller_cannot_fabricate_a_high_minimum_to_abandon_tradable_inventory(owned):
    orch, exchange, instrument = owned
    assert (await orch.submit(request(instrument, qty=0.01)))["status"] == "ALL_FILLED"
    fabricated = replace(instrument, min_notional=100000)
    result = await orch.submit(request(fabricated, side="sell", qty=0.01))
    assert result["status"] == "ALL_FILLED", result
    assert len(exchange.create_order_calls) == 2
    assert Decimal((await orch.get_position("quant", "a", instrument))["dust_qty_native"]) == 0
