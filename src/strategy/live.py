"""Spot-only strategy runtime, with durable decisions and isolated preview state."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from math import isfinite

from src.coordinator.intent import Intent, IntentLeg
from src.market.bars import Bar
from src.market.candles import CandleService
from src.market.instrument import Instrument
from src.market.mtf import bar_contexts, interval_ms, iso_ms
from src.strategy.base import StrategyPosition
from src.strategy.mtf import make_buy_prefilter
from src.strategy.registry import get_strategy


@dataclass(frozen=True)
class StrategyRunConfig:
    task_id: str
    per_trade_usd: float = 1000.0
    execute: bool = False
    strategy: str = "pair_band"
    timeframe: str = "5m"
    interval_seconds: float = 60.0
    window_days: int = 5
    mtf_interval: str = "1d"
    mtf_sma: int = 10
    strategy_params: dict = field(default_factory=dict)
    account_ids: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.task_id.strip():
            raise ValueError("A stable task_id is required for a strategy run")
        if self.strategy != "pair_band":
            raise ValueError("The first live strategy release supports pair_band only")
        if not isfinite(self.per_trade_usd) or self.per_trade_usd <= 0:
            raise ValueError("per_trade_usd must be positive and finite")
        if not isfinite(self.interval_seconds) or self.interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive and finite")
        if not re.fullmatch(r"[1-9][0-9]*[mhdw]", self.timeframe):
            raise ValueError("Invalid candle timeframe")
        if self.mtf_interval and not re.fullmatch(r"[1-9][0-9]*[mhdw]", self.mtf_interval):
            raise ValueError("Invalid coarse candle timeframe")
        if self.window_days <= 0 or self.mtf_sma <= 0:
            raise ValueError("window_days and mtf_sma must be positive")


class StrategyRunner:
    """Evaluate new completed bars and route all real orders through L2.

    The task identity is stable across restarts. Run identity is diagnostic only;
    intent identity derives from task, instrument and bar, never the process UUID.
    """

    def __init__(
        self, orchestrator, store, candles: CandleService, instruments: list[Instrument], config: StrategyRunConfig
    ) -> None:
        if not instruments or any(inst.market_type != "spot" for inst in instruments):
            raise ValueError("pair_band execution requires explicit spot instruments")
        if len({inst.instrument_key for inst in instruments}) != len(instruments):
            raise ValueError("Duplicate instruments in strategy configuration")
        if len({(inst.venue, inst.network, inst.base) for inst in instruments}) != len(instruments):
            raise ValueError("A strategy task may only trade one quote pair per venue and base asset")
        if config.execute and orchestrator is None:
            raise ValueError("Live strategy execution requires an L2 orchestrator")
        self._orch = orchestrator
        self._store = store
        self._candles = candles
        self._instruments = sorted(instruments, key=lambda inst: inst.instrument_key)
        self.config = config
        self.run_id = str(uuid.uuid4())
        self._owner = "quant" if config.execute else "quant-preview"
        self._state: dict | None = None
        self._strategies = {}
        self._loaded = set()
        fingerprint = {"config": asdict(config), "instruments": [inst.instrument_key for inst in self._instruments]}
        self._fingerprint = hashlib.sha256(json.dumps(fingerprint, sort_keys=True).encode()).hexdigest()

    async def initialize(self) -> None:
        async with self._store.task_lock(self._owner, self.config.task_id):
            await self._initialize_unlocked(reload=True)

    async def _initialize_unlocked(self, *, reload: bool = False) -> None:
        if reload:
            self._state = None
            self._strategies.clear()
            self._loaded.clear()
        if self._state is not None:
            return
        state = await self._store.get_task_state(self._owner, self.config.task_id)
        if state is not None and state.get("fingerprint") != self._fingerprint:
            raise ValueError(f"Task {self.config.task_id} configuration changed; use a new task identity")
        self._state = state or {
            "fingerprint": self._fingerprint,
            "progress": {},
            "fills": {},
            "positions": {},
            "pending": None,
        }
        await self._save()

    async def run(self) -> None:
        async with self._store.task_lock(self._owner, self.config.task_id):
            await self._initialize_unlocked(reload=True)
            while True:
                await self._tick_unlocked()
                await asyncio.sleep(self.config.interval_seconds)

    async def tick(self, *, now_ms: int | None = None) -> list[dict]:
        async with self._store.task_lock(self._owner, self.config.task_id):
            await self._initialize_unlocked(reload=True)
            return await self._tick_unlocked(now_ms=now_ms)

    async def _tick_unlocked(self, *, now_ms: int | None = None) -> list[dict]:
        results = []
        if self._state["pending"] is not None:
            result = await self._resume_pending()
            results.append(result)
            if self._state["pending"] is not None:
                return results
        now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        for inst in self._instruments:
            result = await self._candles.ensure_instrument(
                inst, since_days=self.config.window_days, timeframe=self.config.timeframe
            )
            if result is None:
                continue
            rows = [row for row in result.rows if iso_ms(row["ts"]) + interval_ms(self.config.timeframe) <= now_ms]
            if not rows:
                continue
            key = self._key(inst)
            strategy = self._strategies.get(key)
            if strategy is None:
                params = {"window_days": self.config.window_days, **self.config.strategy_params}
                strategy = get_strategy(self.config.strategy, **params)
                strategy.buy_prefilter = make_buy_prefilter(self.config.mtf_interval, self.config.mtf_sma)
                self._strategies[key] = strategy
            contexts = await self._contexts(inst, rows)
            position = await self._position(inst)
            # Only the latest completed bar may trade on startup/restart. Older bars
            # rebuild the window and never replay historical orders after downtime.
            was_loaded = key in self._loaded
            if not was_loaded:
                for index, row in enumerate(rows[:-1]):
                    strategy.on_bar(Bar.from_row(row, contexts[index]), position)
                self._loaded.add(key)
            latest = rows[-1]
            last = self._state["progress"].get(key)
            if last is not None and was_loaded:
                for index, row in enumerate(rows[:-1]):
                    if iso_ms(row["ts"]) > iso_ms(last):
                        strategy.on_bar(Bar.from_row(row, contexts[index]), position)
            if last is not None and iso_ms(latest["ts"]) <= iso_ms(last):
                continue
            context = {**contexts[-1], "decision_ts": now_ms / 1000}
            signal = strategy.on_bar(Bar.from_row(latest, context), position)
            if signal is None:
                self._state["progress"][key] = latest["ts"]
                await self._save()
                continue
            if not self.config.execute:
                quantity = self.config.per_trade_usd / signal.price if signal.direction == "buy" else 0.0
                self._state["positions"][key] = {"quantity": quantity, "avg_cost": signal.price if quantity else 0.0}
                self._state["fills"][key] = datetime.fromisoformat(latest["ts"]).timestamp()
                self._state["progress"][key] = latest["ts"]
                await self._save()
                results.append(
                    {
                        "status": "PREVIEW",
                        "simulated": True,
                        "instrument": inst.instrument_key,
                        "side": signal.direction,
                        "bar_ts": latest["ts"],
                    }
                )
                continue
            held = await self._orch.get_position("quant", self.config.task_id, inst)
            quantity = float(held["qty_native"]) if held else 0.0
            if signal.direction == "sell" and quantity <= 0:
                self._state["progress"][key] = latest["ts"]
                await self._save()
                continue
            pending = {
                "instrument": key,
                "side": signal.direction,
                "quantity": quantity,
                "notional": self.config.per_trade_usd,
                "bar_ts": latest["ts"],
                "run_id": self.run_id,
                "intent_id": str(
                    uuid.uuid5(uuid.NAMESPACE_URL, f"omnitrade:quant:{self.config.task_id}:{key}:{latest['ts']}")
                ),
            }
            self._state["pending"] = pending
            await self._save()  # write decision before submission; replay keeps the same ID
            result = await self._orch.submit(self._intent(inst, pending))
            await self._apply_result(result, pending)
            results.append(result)
            if self._state["pending"] is not None:
                break
        return results

    async def _contexts(self, instrument: Instrument, rows: list[dict]) -> list[dict]:
        if not self.config.mtf_interval:
            return [{} for _ in rows]
        coarse = await self._candles.ensure_instrument(
            instrument,
            since_days=max(self.config.window_days, self.config.mtf_sma + 2),
            timeframe=self.config.mtf_interval,
        )
        derived = await self._candles.ensure_derived(
            instrument, self.config.mtf_interval, since_days=self.config.window_days
        )
        return bar_contexts(rows, derived, coarse.rows if coarse else [], self.config.mtf_interval, self.config.mtf_sma)

    async def _position(self, inst: Instrument) -> StrategyPosition:
        key = self._key(inst)
        if not self.config.execute:
            value = self._state["positions"].get(key, {})
            return StrategyPosition(
                value.get("quantity", 0.0), value.get("avg_cost", 0.0), self._state["fills"].get(key)
            )
        held = await self._orch.get_position("quant", self.config.task_id, inst)
        total = float(held["qty_native"]) if held else 0.0
        avg_cost = float(held.get("cost_usd", 0)) / total if total > 0 else 0.0
        # Dust remains task-owned inventory but does not suppress a new fixed-budget buy.
        return StrategyPosition(total, avg_cost, self._state["fills"].get(key))

    def _intent(self, inst: Instrument, pending: dict) -> Intent:
        is_buy = pending["side"] == "buy"
        leg = IntentLeg(
            inst,
            pending["side"],
            notional_usd=pending["notional"] if is_buy else None,
            quantity_native=None if is_buy else pending["quantity"],
            position_effect="open" if is_buy else "close",
        )
        return Intent.from_legs(
            [leg], owner="quant", task_id=self.config.task_id, run_id=pending["run_id"], intent_id=pending["intent_id"]
        )

    async def _resume_pending(self) -> dict:
        pending = self._state["pending"]
        result = await self._orch.query(pending["intent_id"])
        if result is None or result.get("status") == "NOT_FOUND":
            inst = next(inst for inst in self._instruments if self._key(inst) == pending["instrument"])
            result = await self._orch.submit(self._intent(inst, pending))
        await self._apply_result(result, pending)
        return result

    async def _apply_result(self, result: dict, pending: dict) -> None:
        status = result.get("status")
        if status not in {"ALL_FILLED", "REJECTED", "ROLLED_BACK", "RESIDUAL_DUST", "CANCELLED", "RESOLVED_MANUAL"}:
            return  # UNKNOWN, partial close, manual and executing states stay blocked
        key = pending["instrument"]
        if status in {"ALL_FILLED", "RESIDUAL_DUST"}:
            completed_at = result.get("completed_at")
            if not completed_at:
                raise ValueError("Completed execution lacks its persisted completion time")
            self._state["fills"][key] = datetime.fromisoformat(completed_at.replace("Z", "+00:00")).timestamp()
        self._state["progress"][key] = pending["bar_ts"]
        self._state["pending"] = None
        await self._save()

    async def _save(self) -> None:
        await self._store.save_task_state(self._owner, self.config.task_id, self._state)

    @staticmethod
    def _key(inst: Instrument) -> str:
        return "|".join(inst.instrument_key)
