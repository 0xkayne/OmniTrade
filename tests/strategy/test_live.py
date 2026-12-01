"""Runtime decisions persist independently of process lifetime and real account funds."""

import json
import time
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

from src.market.asset import Asset
from src.market.candles import FillResult
from src.market.instrument import Instrument, NetworkType
from src.market.mtf import iso
from src.persistence.store import PersistenceStore
from src.strategy.live import StrategyRunConfig, StrategyRunner

START = 1_700_000_000_000
STEP = 300_000


def _instrument(symbol="BTC"):
    return Instrument(
        "binance",
        NetworkType.TESTNET,
        "spot",
        Asset(symbol),
        Asset("USDT"),
        symbol + "USDT",
        min_qty=0.001,
        qty_step=0.001,
    )


def _row(index, close, high=None):
    return {"ts": iso(START + index * STEP), "open": close, "high": high or close, "low": close, "close": close}


class _Candles:
    def __init__(self, rows):
        self.rows = rows

    async def ensure_instrument(self, inst, **kwargs):
        return FillResult(inst.venue, self.rows, instrument=inst)


class _Orchestrator:
    def __init__(self, statuses=None):
        self.statuses = list(statuses or ["ALL_FILLED"])
        self.submissions = []
        self.responses = {}
        self.held = None
        self.crash = False
        self.fill_price = 90.0
        self.completed_ms = START + 3 * STEP

    async def get_position(self, owner, task_id, instrument):
        return deepcopy(self.held)

    async def query(self, intent_id):
        return self.responses.get(intent_id)

    async def submit(self, intent):
        self.submissions.append(intent)
        status = self.statuses.pop(0) if self.statuses else "ALL_FILLED"
        response = {"status": status, "intent_id": intent.intent_id, "completed_at": iso(self.completed_ms)}
        self.responses[intent.intent_id] = response
        if status == "ALL_FILLED":
            leg = intent.legs[0]
            qty = leg.notional_usd / self.fill_price if leg.side == "buy" else 0
            self.held = {"qty_native": str(qty), "dust_qty_native": "0", "cost_usd": str(qty * self.fill_price)}
        if self.crash:
            self.crash = False
            raise RuntimeError("process stopped after remote acceptance")
        return response


async def _env(tmp_path, *, execute=True, statuses=None, task_id="pair-btc"):
    store = PersistenceStore(Path(":memory:"), tmp_path / "audit")
    await store.initialize()
    orch = _Orchestrator(statuses)
    candles = _Candles([_row(0, 100), _row(1, 100), _row(2, 89, 95)])
    config = StrategyRunConfig(task_id, execute=execute, mtf_interval="", strategy_params={"cooldown_hours": 0})
    return store, orch, candles, config


async def test_rejected_buy_is_not_a_holding_and_same_bar_is_not_retried(tmp_path):
    store, orch, candles, config = await _env(tmp_path, statuses=["REJECTED", "ALL_FILLED"])
    try:
        runner = StrategyRunner(orch, store, candles, [_instrument()], config)
        assert (await runner.tick(now_ms=START + 3 * STEP))[0]["status"] == "REJECTED"
        assert not await runner.tick(now_ms=START + 3 * STEP)
        assert len(orch.submissions) == 1
        candles.rows.append(_row(3, 88, 94))
        await runner.tick(now_ms=START + 4 * STEP)
        assert [request.legs[0].side for request in orch.submissions] == ["buy", "buy"]
    finally:
        await store.close()


async def test_restart_recovers_accepted_pending_without_duplicate_order(tmp_path):
    store, orch, candles, config = await _env(tmp_path)
    try:
        orch.crash = True
        with pytest.raises(RuntimeError, match="remote acceptance"):
            await StrategyRunner(orch, store, candles, [_instrument()], config).tick(now_ms=START + 3 * STEP)
        pending = (await store.get_task_state("quant", config.task_id))["pending"]
        assert pending["intent_id"] == orch.submissions[0].intent_id
        restarted = StrategyRunner(orch, store, candles, [_instrument()], config)
        await restarted.tick(now_ms=START + 3 * STEP)
        assert len(orch.submissions) == 1
        assert (await store.get_task_state("quant", config.task_id))["pending"] is None
    finally:
        await store.close()


async def test_unknown_blocks_new_bars_until_recovery(tmp_path):
    store, orch, candles, config = await _env(tmp_path, statuses=["NEEDS_MANUAL"])
    try:
        runner = StrategyRunner(orch, store, candles, [_instrument()], config)
        await runner.tick(now_ms=START + 3 * STEP)
        candles.rows.append(_row(3, 88, 94))
        await runner.tick(now_ms=START + 4 * STEP)
        assert len(orch.submissions) == 1
        assert (await store.get_task_state("quant", config.task_id))["pending"] is not None
    finally:
        await store.close()


async def test_restart_preserves_completed_execution_cooldown(tmp_path, monkeypatch):
    store, orch, candles, config = await _env(tmp_path)
    config = replace(config, strategy_params={"cooldown_hours": 6})
    try:
        orch.crash = True
        with pytest.raises(RuntimeError, match="remote acceptance"):
            await StrategyRunner(orch, store, candles, [_instrument()], config).tick(now_ms=START + 3 * STEP)
        candles.rows.append(_row(86, 120, 120))
        now_ms = START + 87 * STEP
        monkeypatch.setattr("src.strategy.live.time.time", lambda: now_ms / 1000)
        orch.completed_ms = now_ms
        restarted = StrategyRunner(orch, store, candles, [_instrument()], config)
        results = await restarted.tick(now_ms=now_ms)
        # Querying the buy seven hours later must not restart its six-hour cooldown.
        assert [request.legs[0].side for request in orch.submissions] == ["buy", "sell"]
        assert len(results) == 2
        assert results[0]["completed_at"] == iso(START + 3 * STEP)
    finally:
        await store.close()


async def test_preview_is_isolated_from_later_real_execution(tmp_path):
    store, orch, candles, config = await _env(tmp_path, execute=False)
    try:
        result = await StrategyRunner(orch, store, candles, [_instrument()], config).tick(now_ms=START + 3 * STEP)
        assert result[0]["simulated"]
        assert not orch.submissions
        assert await store.get_task_state("quant", config.task_id) is None
        real = StrategyRunConfig(config.task_id, execute=True, mtf_interval="", strategy_params={"cooldown_hours": 0})
        await StrategyRunner(orch, store, candles, [_instrument()], real).tick(now_ms=START + 3 * STEP)
        assert len(orch.submissions) == 1
    finally:
        await store.close()


async def test_actual_average_cost_and_owned_quantity_drive_sell(tmp_path):
    store, orch, candles, config = await _env(tmp_path)
    try:
        orch.held = {"qty_native": "2", "dust_qty_native": "0.0001", "cost_usd": "200"}
        candles.rows[-1] = _row(2, 105, 105)
        runner = StrategyRunner(orch, store, candles, [_instrument()], config)
        assert not await runner.tick(now_ms=START + 3 * STEP)  # actual cost 100 -> take-profit 115
        candles.rows.append(_row(3, 120, 120))
        await runner.tick(now_ms=START + 4 * STEP)
        leg = orch.submissions[0].legs[0]
        assert (leg.side, leg.position_effect, leg.quantity_native) == ("sell", "close", 2)
    finally:
        await store.close()


async def test_only_completed_latest_bar_trades_and_startup_does_not_replay_history(tmp_path):
    store, orch, candles, config = await _env(tmp_path)
    try:
        runner = StrategyRunner(orch, store, candles, [_instrument()], config)
        assert not await runner.tick(now_ms=START + 2 * STEP)  # dip bar still forming
        await runner.tick(now_ms=START + 3 * STEP)
        assert len(orch.submissions) == 1
        other = StrategyRunConfig("fresh-task", execute=True, mtf_interval="")
        orch.held = None
        candles.rows.append(_row(3, 110, 110))
        await StrategyRunner(orch, store, candles, [_instrument()], other).tick(now_ms=START + 4 * STEP)
        assert len(orch.submissions) == 1  # historical dip only warmed the window
    finally:
        await store.close()


async def test_changed_configuration_cannot_reuse_task_identity(tmp_path):
    store, orch, candles, config = await _env(tmp_path)
    try:
        await StrategyRunner(orch, store, candles, [_instrument()], config).initialize()
        other = StrategyRunConfig(config.task_id, per_trade_usd=10, execute=True, mtf_interval="")
        with pytest.raises(ValueError, match="configuration changed"):
            await StrategyRunner(orch, store, candles, [_instrument()], other).initialize()
    finally:
        await store.close()


async def test_same_task_cannot_share_base_inventory_between_quote_pairs(tmp_path):
    store, orch, candles, config = await _env(tmp_path)
    try:
        other_quote = replace(_instrument(), quote=Asset("USDC"), venue_symbol="BTCUSDC")
        with pytest.raises(ValueError, match="one quote pair"):
            StrategyRunner(orch, store, candles, [_instrument(), other_quote], config)
    finally:
        await store.close()


async def test_pending_decision_without_remote_record_is_resubmitted_with_same_id(tmp_path):
    store, orch, candles, config = await _env(tmp_path)
    try:
        orch.crash = True
        with pytest.raises(RuntimeError):
            await StrategyRunner(orch, store, candles, [_instrument()], config).tick(now_ms=START + 3 * STEP)
        original = orch.submissions[0].intent_id
        orch.responses.clear()  # simulate interruption before the request reached the exchange
        orch.held = None
        await StrategyRunner(orch, store, candles, [_instrument()], config).tick(now_ms=START + 3 * STEP)
        assert [request.intent_id for request in orch.submissions] == [original, original]
    finally:
        await store.close()


async def test_same_task_is_excluded_before_progress_or_execution(tmp_path):
    store, orch, candles, config = await _env(tmp_path)
    try:
        async with store.task_lock("quant", config.task_id):
            with pytest.raises(RuntimeError, match="already running"):
                await StrategyRunner(orch, store, candles, [_instrument()], config).tick(now_ms=START + 3 * STEP)
        assert not orch.submissions
        await StrategyRunner(orch, store, candles, [_instrument()], config).tick(now_ms=START + 3 * STEP)
        assert len(orch.submissions) == 1
    finally:
        await store.close()


async def test_task_lock_excludes_other_store_for_same_database(tmp_path):
    first = PersistenceStore(tmp_path / "db.sqlite", tmp_path / "audit")
    second = PersistenceStore(tmp_path / "db.sqlite", tmp_path / "audit")
    await first.initialize()
    await second.initialize()
    try:
        async with first.task_lock("quant", "same"):
            with pytest.raises(RuntimeError, match="already running"):
                async with second.task_lock("quant", "same"):
                    pytest.fail("Another connection acquired the same task lock")
            async with second.task_lock("quant", "other"):
                pass
        async with second.task_lock("quant", "same"):
            pass
    finally:
        await first.close()
        await second.close()


async def test_real_kernel_roundtrip_and_restart_preserve_external_spot_balance(tmp_path, monkeypatch):
    from src.coordinator.orchestrator import Orchestrator
    from src.exchange.mock import MockExchange
    from src.market.candles import CandleService
    from src.market.quote_fetcher import QuoteFetcher
    from src.market.registry import InstrumentRegistry

    instrument = _instrument()
    exchange = MockExchange("binance")
    exchange.set_markets([instrument])
    exchange.set_balance("BTC", 2)
    exchange.set_balance("USDT", 100_000)
    exchange.set_orderbook(instrument.venue_symbol, [[89.99, 100]], [[90.01, 100]])
    original_create = exchange.create_order

    async def immediate_fill(symbol, order_type, side, amount, price=None, params=None):
        actual_price = 90.01 if side == "buy" else 119.99
        exchange.inject_next_order_result(
            symbol,
            {
                "id": f"live-{side}",
                "status": "closed",
                "filled": amount,
                "average": actual_price,
                "fee": {"cost": amount * actual_price * 0.001, "currency": "USDT"},
            },
        )
        return await original_create(symbol, order_type, side, amount, price, params)

    monkeypatch.setattr(exchange, "create_order", immediate_fill)
    integration_start = int(time.time() * 1000) - 3 * STEP
    rows = [_row(0, 100), _row(1, 100), _row(2, 89, 95)]
    exchange.set_ohlcv(
        instrument.venue_symbol,
        [
            [integration_start + i * STEP, row["open"], row["high"], row["low"], row["close"], 1]
            for i, row in enumerate(rows)
        ],
    )
    registry = InstrumentRegistry()
    registry.add(instrument)
    store = PersistenceStore(tmp_path / "execution.sqlite", tmp_path / "audit")
    await store.initialize()
    orch = Orchestrator(
        registry, QuoteFetcher({"binance": exchange}), {"binance": exchange}, store, use_websocket=False
    )
    candles = CandleService({"binance": exchange}, registry, store)
    clock = [integration_start + 3 * STEP]
    monkeypatch.setattr(candles, "_now_ms", lambda: clock[0])
    config = StrategyRunConfig(
        "real-roundtrip", per_trade_usd=900, execute=True, mtf_interval="", strategy_params={"cooldown_hours": 0}
    )
    try:
        runner = StrategyRunner(orch, store, candles, [instrument], config)
        opened = await runner.tick(now_ms=clock[0])
        assert opened[0]["status"] == "ALL_FILLED", json.dumps(opened, indent=2)
        held = await orch.get_position("quant", config.task_id, instrument)
        qty = float(held["qty_native"])
        assert qty > 0
        restarted = StrategyRunner(orch, store, candles, [instrument], config)
        assert not await restarted.tick(now_ms=clock[0])
        assert len(exchange.create_order_calls) == 1
        clock[0] += STEP
        exchange.set_orderbook(instrument.venue_symbol, [[119.99, 100]], [[120.01, 100]])
        exchange.set_ohlcv(instrument.venue_symbol, [[integration_start + 3 * STEP, 120, 120, 120, 120, 1]])
        closed = await restarted.tick(now_ms=clock[0])
        assert closed[0]["status"] in {"ALL_FILLED", "RESIDUAL_DUST"}, closed
        assert exchange.create_order_calls[-1]["amount"] == pytest.approx(qty)
        assert float((await orch.get_position("quant", config.task_id, instrument))["qty_native"]) == 0
        assert (await exchange.fetch_balance())["total"]["BTC"] == pytest.approx(2)
    finally:
        await orch.close()


async def test_live_runner_accepts_only_explicit_spot_instruments(tmp_path):
    store, orch, candles, config = await _env(tmp_path)
    try:
        perp = replace(_instrument(), market_type="perp")
        with pytest.raises(ValueError, match="explicit spot instruments"):
            StrategyRunner(orch, store, candles, [perp], config)
        with pytest.raises(ValueError, match="explicit spot instruments"):
            StrategyRunner(orch, store, candles, [], config)
    finally:
        await store.close()
