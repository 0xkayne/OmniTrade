"""Spread-cycle business transitions backed exclusively by the shared L2 kernel."""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, dataclass, replace
from math import isfinite
from typing import TYPE_CHECKING, Any

from src.coordinator.intent import Intent, IntentLeg
from src.market.instrument import NetworkType

from .lifecycle import transition_cycle
from .models import ArbCycle

if TYPE_CHECKING:
    from src.coordinator.orchestrator import Orchestrator


@dataclass(frozen=True)
class LegResult:
    role: str
    venue: str
    client_order_id: str
    order_id: str | None
    status: str
    filled_qty_base: float | None
    avg_price: float | None
    fee_usd: float | None
    error: str | None = None


@dataclass(frozen=True)
class HedgedExecutionResult:
    cycle: ArbCycle
    legs: tuple[LegResult, ...]
    status: str
    error: str | None = None


class HedgedExecutor:
    """Translate a spread cycle to L2 requests without sending venue orders."""

    def __init__(
        self,
        exchanges: dict[str, Any],
        store: Any | None = None,
        *,
        orchestrator: Orchestrator | None = None,
        dry_run: bool = True,
        simulate: bool = False,
        execution_mode: str = "offline",
        testnet_confirmed: bool = False,
        timeout_seconds: float = 2.0,
        verify_flat_on_close: bool = False,
    ) -> None:
        if execution_mode not in {"offline", "testnet", "mainnet"}:
            raise ValueError("execution_mode must be offline, testnet, or mainnet")
        if not isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive and finite")
        self.exchanges, self.store, self.orchestrator = exchanges, store, orchestrator
        self.dry_run, self.simulate, self.execution_mode = dry_run, simulate, execution_mode
        self.testnet_confirmed, self.timeout_seconds = testnet_confirmed, timeout_seconds
        self.verify_flat_on_close = verify_flat_on_close

    def _assert_submission_allowed(self, cycle: ArbCycle | None = None) -> None:
        if self.dry_run:
            raise RuntimeError("arbitrage executor is in dry_run mode")
        if self.execution_mode == "mainnet":
            raise RuntimeError("mainnet spread arbitrage execution is disabled")
        if cycle is not None and any(
            instrument is not None and (instrument.is_inverse or instrument.contract_size != 1)
            for instrument in (cycle.pair.instrument_a, cycle.pair.instrument_b)
        ):
            raise RuntimeError("arbitrage execution requires linear unit contracts")
        if self.execution_mode == "offline":
            if not self.simulate:
                raise RuntimeError("offline execution requires explicit simulate=True")
            if any(exchange.__class__.__module__ != "src.exchange.mock" for exchange in self.exchanges.values()):
                raise RuntimeError("offline simulation requires src.exchange.mock.MockExchange adapters")
            return
        if not self.testnet_confirmed:
            raise RuntimeError("testnet execution requires testnet_confirmed=True")
        if any(
            getattr(exchange, "network_type", None) is not NetworkType.TESTNET for exchange in self.exchanges.values()
        ):
            raise RuntimeError("testnet execution requires testnet exchange adapters")
        if cycle is not None:
            pair = cycle.pair
            for role, venue, symbol, instrument in (
                ("a", pair.venue_a, pair.symbol_a, pair.instrument_a),
                ("b", pair.venue_b, pair.symbol_b, pair.instrument_b),
            ):
                if instrument is None:
                    raise RuntimeError(f"testnet execution requires instrument metadata for leg {role}")
                if (
                    instrument.network is not NetworkType.TESTNET
                    or instrument.venue != venue
                    or instrument.venue_symbol != symbol
                    or instrument.market_type != "perp"
                    or instrument.base.symbol != pair.base
                    or instrument.is_inverse
                    or instrument.contract_size != 1
                    or instrument.listing_status != "trading"
                ):
                    raise RuntimeError(f"{venue}: testnet execution requires matching linear unit perp instruments")
                exchange = self.exchanges.get(venue)
                if exchange is None:
                    raise RuntimeError(f"missing exchange adapter: {venue}")
                capabilities = exchange.order_capabilities(instrument)
                if not capabilities.has_client_order_id or "IOC" not in capabilities.time_in_force:
                    raise RuntimeError(f"{venue}: client order IDs and IOC are required for testnet execution")
            if (
                not {pair.venue_a, pair.venue_b} <= {"arcus", "hyperliquid", "binance"}
                or len({pair.venue_a, pair.venue_b}) != 2
                or pair.market_type != "perp"
                or pair.contract_size_a != 1
                or pair.contract_size_b != 1
                or pair.hedge_ratio != 1
            ):
                raise RuntimeError(
                    "testnet supports only unit linear perp pairs across Arcus, Hyperliquid, and Binance"
                )
        if self.store is None:
            raise RuntimeError("testnet execution requires a durable persistence store")

    @staticmethod
    def intent_id(cycle_id: str, purpose: str) -> str:
        return f"{cycle_id}:{purpose}"

    async def open_cycle(
        self,
        cycle: ArbCycle,
        *,
        buy_price: float,
        sell_price: float,
        target_qty: float | None = None,
    ) -> HedgedExecutionResult:
        quantity = cycle.target_qty if target_qty is None else target_qty
        if any(not isfinite(value) or value <= 0 for value in (quantity, buy_price, sell_price)):
            raise ValueError("quantity and limit prices must be positive and finite")
        if self.dry_run:
            return HedgedExecutionResult(cycle, (), "DRY_RUN")
        try:
            self._assert_submission_allowed(cycle)
            self._assert_kernel(cycle)
            if cycle.status != "detected":
                raise ValueError(f"{cycle.cycle_id}: only a detected cycle can open")
            if self.store is not None and await self.store.get_arbitrage_cycle(cycle.cycle_id) is not None:
                return HedgedExecutionResult(cycle, (), "RECOVERY", "persisted cycle requires reconciliation")
            intent = self._intent(cycle, (quantity, quantity), buy_price, sell_price, closing=False)
        except (RuntimeError, ValueError) as exc:
            return HedgedExecutionResult(cycle, (), "REJECTED", str(exc))
        current = transition_cycle(transition_cycle(replace(cycle, target_qty=quantity), "prechecked"), "opening")
        await self._create_cycle(current)
        try:
            result = await self.orchestrator.submit(intent)
            return await self._apply_result(current, result, closing=False)
        except BaseException:
            await asyncio.shield(self._save_cycle(replace(current, status="recovery"), "opening result interrupted"))
            raise

    async def close_cycle(self, cycle: ArbCycle, *, buy_price: float, sell_price: float) -> HedgedExecutionResult:
        if self.dry_run:
            return HedgedExecutionResult(cycle, (), "DRY_RUN")
        try:
            self._assert_submission_allowed(cycle)
            self._assert_kernel(cycle)
            if cycle.status != "open":
                raise ValueError(f"{cycle.cycle_id}: only an open cycle can close")
            inventory = [
                await self.orchestrator.get_position("arbitrage.spread", cycle.cycle_id, inst)
                for inst in (cycle.pair.instrument_a, cycle.pair.instrument_b)
            ]
            signed = [float(item["qty_native"]) if item else 0 for item in inventory]
            long_a = cycle.direction == "buy_a_sell_b"
            if any(
                value == 0 or (value > 0) != (long_a if index == 0 else not long_a)
                for index, value in enumerate(signed)
            ):
                raise ValueError(f"{cycle.cycle_id}: owned hedge quantities require explicit recovery")
            quantities = tuple(abs(value) for value in signed)
            intent = self._intent(cycle, quantities, buy_price, sell_price, closing=True)
        except (RuntimeError, ValueError) as exc:
            return HedgedExecutionResult(cycle, (), "REJECTED", str(exc))
        current = transition_cycle(cycle, "closing")
        await self._save_cycle(current)
        try:
            result = await self.orchestrator.submit(intent)
            outcome = await self._apply_result(current, result, closing=True, save=False)
            if outcome.status == "CLOSED" and self.verify_flat_on_close:
                try:
                    await self._verify_closed_accounts(outcome.cycle)
                except Exception as exc:
                    outcome = replace(
                        outcome,
                        cycle=replace(outcome.cycle, status="recovery"),
                        status="RECOVERY",
                        error=f"final account verification failed: {exc}",
                    )
            await self._save_cycle(outcome.cycle, outcome.error)
            return outcome
        except BaseException:
            await asyncio.shield(self._save_cycle(replace(current, status="recovery"), "closing result interrupted"))
            raise

    def _assert_kernel(self, cycle: ArbCycle) -> None:
        if self.orchestrator is None:
            raise ValueError(f"{cycle.cycle_id}: an injected shared execution kernel is required")
        if any(inst is None for inst in (cycle.pair.instrument_a, cycle.pair.instrument_b)):
            raise ValueError(f"{cycle.cycle_id}: execution requires resolved instrument metadata")

    def _intent(self, cycle, quantities, buy_price, sell_price, *, closing):
        legs = []
        for index, instrument in enumerate((cycle.pair.instrument_a, cycle.pair.instrument_b)):
            buying = (cycle.direction == "buy_a_sell_b") == (index == 0)
            side = "buy" if buying != closing else "sell"
            legs.append(
                IntentLeg(
                    instrument,
                    side,
                    quantity_native=quantities[index],
                    position_effect="close" if closing else "open",
                    limit_price=buy_price if side == "buy" else sell_price,
                    leg_id="a" if index == 0 else "b",
                )
            )
        # Testnet canary crosses two venues plus funding/statistics enrichment;
        # the default 1000ms quote window is too tight for that round trip.
        max_quote_age_ms = 5000.0 if self.execution_mode == "testnet" else 1000.0
        return Intent.from_legs(
            legs,
            owner="arbitrage.spread",
            task_id=cycle.cycle_id,
            intent_id=self.intent_id(cycle.cycle_id, "close" if closing else "open"),
            time_in_force="IOC",
            execute_timeout_seconds=self.timeout_seconds,
            max_slippage_pct=0.5,
            compensation_slippage_pct=0.5,
            max_quote_age_ms=max_quote_age_ms,
        )

    async def _apply_result(self, cycle, result, *, closing, save=True):
        facts = {item["venue"]: item for item in result.get("legs", [])}
        legs = []
        signed = []
        uncertain = False
        for role, instrument in (("a", cycle.pair.instrument_a), ("b", cycle.pair.instrument_b)):
            fact = facts.get(instrument.venue)
            if fact is not None:
                filled = None
                if fact.get("filled_qty_native") is not None:
                    filled = instrument.base_equivalent(float(fact["filled_qty_native"]), fact.get("avg_price") or 1)
                legs.append(
                    LegResult(
                        role,
                        instrument.venue,
                        fact.get("client_order_id", ""),
                        fact.get("order_id"),
                        str(fact.get("status", "unknown")).lower(),
                        filled,
                        fact.get("avg_price"),
                        fact.get("fee"),
                        fact.get("error"),
                    )
                )
            inventory = await self.orchestrator.get_position("arbitrage.spread", cycle.cycle_id, instrument)
            signed.append(float(inventory["qty_native"]) if inventory else 0)
            if inventory:
                uncertain |= bool(inventory.get("uncertain") or inventory.get("pending_intent_id"))
                uncertain |= float(inventory.get("dust_qty_native", 0)) != 0
        remaining = [abs(value) for value in signed]
        uncertain |= any(not isfinite(value) for value in signed)
        long_a = cycle.direction == "buy_a_sell_b"
        matched_hedge = (
            signed[0] != 0
            and (signed[0] > 0) == long_a
            and (signed[1] > 0) != long_a
            and abs(signed[0] + signed[1]) <= 1e-12
        )
        status = result.get("status")
        reason = result.get("reason") or "; ".join(leg.error for leg in legs if leg.error) or None
        failures = result.get("validation_failures") or []
        if failures:
            detail = "; ".join(
                f"{item.get('venue')}: {item.get('reason')}" for item in failures if isinstance(item, dict)
            )
            if detail:
                reason = f"{reason}: {detail}" if reason else detail
        if uncertain:
            business_status, reason = "recovery", "owned quantities remain unresolved"
        elif status == "ALL_FILLED":
            business_status = "closed" if closing else "open"
            if (closing and any(remaining)) or (not closing and not matched_hedge):
                business_status, reason = "recovery", "L2 result and owned quantities require reconciliation"
        elif status == "ROLLED_BACK" and not closing:
            business_status = "recovery" if any(remaining) else "closed"
        elif status in {"REJECTED", "DRY_RUN"}:
            business_status = (
                ("open" if matched_hedge else "recovery") if closing else ("recovery" if any(remaining) else "rejected")
            )
        else:
            business_status = "recovery"
            reason = reason or f"{cycle.cycle_id}: L2 execution is {status}; explicit recovery required"
        current = replace(
            transition_cycle(cycle, business_status), filled_qty_a=remaining[0], filled_qty_b=remaining[1]
        )
        if business_status == "recovery":
            reason = reason or "L2 result and owned quantities require reconciliation"
        if save:
            await self._save_cycle(current, reason)
        public_status = business_status.upper()
        if business_status != "recovery" and status in {"REJECTED", "DRY_RUN", "ROLLED_BACK"}:
            public_status = status
        return HedgedExecutionResult(current, tuple(legs), public_status, reason)

    async def _verify_closed_accounts(self, cycle: ArbCycle) -> None:
        """Canary's account baseline check is read-only; L2 owns order handling."""
        for instrument in (cycle.pair.instrument_a, cycle.pair.instrument_b):
            exchange = self.exchanges[instrument.venue]
            position = await asyncio.wait_for(exchange.fetch_order_position(instrument), self.timeout_seconds)
            if (
                position.symbol != instrument.venue_symbol
                or not isfinite(position.qty_native)
                or position.qty_native != 0
            ):
                raise ValueError(f"{instrument.venue}: closing position is not flat")
            orders = await asyncio.wait_for(
                exchange.fetch_open_orders(instrument.venue_symbol, params=exchange.account_params(instrument)),
                self.timeout_seconds,
            )
            if not isinstance(orders, list) or orders:
                raise ValueError(f"{instrument.venue}: closing orders remain unverified")

    async def _create_cycle(self, cycle: ArbCycle) -> None:
        if self.store is None:
            return
        context = {
            "managed_by": "coordinator",
            "owner": "arbitrage.spread",
            "task_id": cycle.cycle_id,
            "open_intent_id": self.intent_id(cycle.cycle_id, "open"),
            "close_intent_id": self.intent_id(cycle.cycle_id, "close"),
            "execution_mode": self.execution_mode,
            "pair": asdict(cycle.pair),
        }
        await self.store.create_arbitrage_cycle(
            cycle_id=cycle.cycle_id,
            base=cycle.pair.base,
            market_type=cycle.pair.market_type,
            direction=cycle.direction,
            venue_buy=cycle.pair.venue_a,
            venue_sell=cycle.pair.venue_b,
            symbol_buy=cycle.pair.symbol_a,
            symbol_sell=cycle.pair.symbol_b,
            target_qty_base=cycle.target_qty,
            status=cycle.status.upper(),
            execution_context_json=json.dumps(context, default=lambda value: value.value),
        )

    async def _save_cycle(self, cycle: ArbCycle, reason: str | None = None) -> None:
        if self.store is None:
            return
        fields = {"status": cycle.status.upper(), "failure_reason": reason}
        if cycle.status == "open":
            fields["opened_qty_base"] = min(cycle.filled_qty_a, cycle.filled_qty_b)
        elif cycle.status == "closed":
            saved = await self.store.get_arbitrage_cycle(cycle.cycle_id)
            fields["closed_qty_base"] = saved["opened_qty_base"]
        await self.store.update_arbitrage_cycle(cycle.cycle_id, **fields)


__all__ = ["HedgedExecutionResult", "HedgedExecutor", "LegResult"]
