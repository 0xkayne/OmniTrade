"""Execution-owned positions: exclusive ownership and confirmed inventory facts."""

import json
import math
import time
from decimal import Decimal

from src.persistence.execution import ExecutionPnlRow

from .leg_orders import LegOrderManager
from .protection import compute_leg_qty


def execution_resource_key(exchange, instrument) -> str:
    family = exchange.account_params(instrument)
    asset = instrument.base.symbol if instrument.market_type == "spot" else instrument.venue_symbol
    return json.dumps(
        [
            instrument.venue,
            instrument.network.value,
            getattr(exchange, "execution_account_id", "default"),
            sorted(family.items()),
            asset,
        ],
        separators=(",", ":"),
    )


async def fresh_spot_balance(exchange, instrument) -> tuple[float, float]:
    params = exchange.account_params(instrument)
    exchange.invalidate_balance_cache(params)
    balance = await exchange.fetch_balance(params=params)
    asset = instrument.base.symbol
    free = balance["free"].get(asset, 0.0) if isinstance(balance.get("free"), dict) else None
    total = balance["total"].get(asset, 0.0) if isinstance(balance.get("total"), dict) else None
    if total is None and free is not None and asset in (balance.get("used") or {}):
        total = free + balance["used"][asset]
    if any(value is None or not math.isfinite(value) or value < 0 for value in (total, free)):
        raise ValueError(f"{instrument.venue}:{asset}: missing or invalid fresh spot balance")
    return float(total), float(free)


def spot_balance_delta(lex) -> float:
    """Signed physical inventory change, including base-denominated fees."""
    base = lex.leg.instrument.base.symbol
    fees = sum(
        float(fee.get("cost") or 0)
        for snapshot in lex.snapshots
        for fee in snapshot.fees
        if fee.get("currency") == base
    )
    return (1 if lex.side == "buy" else -1) * lex.filled_qty_native - fees


def is_untradeable_dust(instrument, quantity: float, price: float) -> bool:
    if quantity <= 1e-12:
        return False
    tradable = compute_leg_qty(instrument, quantity)
    return (
        tradable <= 0
        or tradable < instrument.min_qty
        or instrument.quote_notional(tradable, price) < instrument.min_notional
    )


class ExecutionInventory:
    def __init__(self, store, exchanges, quote_fetcher):
        self.store = store
        self.exchanges = exchanges
        self.quote_fetcher = quote_fetcher

    async def close_dust(self, intent, registry) -> dict | None:
        """Retain a wholly untradeable owned spot balance without sending an order."""
        if len(intent.legs) != 1 or intent.position_effect != "close":
            return None
        leg = intent.legs[0]
        if leg.instrument.market_type != "spot" or leg.quantity_native is None:
            return None
        from dataclasses import replace

        instrument = next(
            (item for item in registry.list_instruments() if item.instrument_key == leg.instrument.instrument_key), None
        )
        if instrument is None:
            return None
        leg = replace(leg, instrument=instrument)
        exchange = self.exchanges[leg.instrument.venue]
        key = execution_resource_key(exchange, leg.instrument)
        saved = await self.store.get_execution_inventory(key)
        if not saved or (saved["owner"], saved["task_id"]) != (intent.owner, intent.task_id):
            return None
        qty = float(saved["qty_native"])
        if saved.get("uncertain") or saved.get("pending_intent_id") or abs(qty - leg.quantity_native) > 1e-12:
            return None
        quote = await self.quote_fetcher.fetch(leg.instrument, enrich_funding=False, enrich_statistics=False)
        quote.validate(intent.max_quote_age_ms, intent.max_spread_pct)
        if not is_untradeable_dust(leg.instrument, qty, quote.bid_price):
            return None
        total, _ = await fresh_spot_balance(exchange, leg.instrument)
        expected = float(saved["external_baseline"]) + qty + float(saved["dust_qty_native"])
        if abs(total - expected) > 1e-10 or await exchange.fetch_open_orders(
            leg.instrument.venue_symbol, params=exchange.account_params(leg.instrument)
        ):
            return None
        result = {
            "intent_id": intent.intent_id,
            "status": "RESIDUAL_DUST",
            "legs": [],
            "orders_sent": False,
            "reason": "owned spot quantity is below the venue trading minimum",
        }
        entry = dict(
            saved,
            qty_native="0",
            cost_usd="0",
            dust_cost_usd=str(Decimal(saved.get("dust_cost_usd", "0")) + Decimal(saved["cost_usd"])),
            dust_qty_native=str(Decimal(saved["dust_qty_native"]) + Decimal(saved["qty_native"])),
            updated_at=time.time(),
        )
        await self.store.finish_execution(intent.intent_id, result, [entry])
        return result

    async def reserve(self, plan) -> None:
        intent = plan.intent
        entries = []
        for leg in plan.legs:
            exchange = self.exchanges[leg.venue]
            key = execution_resource_key(exchange, leg.instrument)
            saved = await self.store.get_execution_inventory(key)
            owner, task_id = intent.owner or "strategy.onefill", intent.task_id or "onefill"
            if (
                saved
                and (saved["owner"], saved["task_id"]) != (owner, task_id)
                and (
                    float(saved["qty_native"])
                    or float(saved["dust_qty_native"])
                    or saved.get("uncertain")
                    or saved.get("pending_intent_id")
                )
            ):
                raise ValueError(f"{leg.venue}:{leg.instrument.venue_symbol}: owned by another task")
            if not intent.owner:
                if leg.instrument.market_type == "spot" and leg.position_effect == "close":
                    raise ValueError("spot close requires stable execution ownership")
                continue  # Legacy callers still obey claims made by managed tasks.
            if leg.instrument.market_type == "spot" and leg.side == "sell" and leg.position_effect != "close":
                raise ValueError(f"{leg.venue}: managed spot sells require an explicit owned-inventory close")
            same = (
                saved
                and (saved["owner"], saved["task_id"]) == (owner, task_id)
                and (
                    Decimal(saved["qty_native"])
                    or Decimal(saved["dust_qty_native"])
                    or saved.get("uncertain")
                    or saved.get("pending_intent_id")
                )
            )
            qty = float(saved["qty_native"]) if same else 0.0
            dust = float(saved["dust_qty_native"]) if same else 0.0
            cost = float(saved["cost_usd"]) if same else 0.0
            if same and saved.get("uncertain"):
                raise ValueError(f"{key}: inventory facts require recovery")
            leg.resource_key, leg.owner, leg.task_id = key, owner, task_id
            leg.inventory_before_qty, leg.inventory_before_cost, leg.inventory_before_dust = qty, cost, dust
            if leg.instrument.market_type == "spot":
                total, free = await fresh_spot_balance(exchange, leg.instrument)
                external = float(saved["external_baseline"]) if same else total
                if same and abs(total - external - qty - dust) > 1e-10:
                    raise ValueError(f"{leg.venue}:{leg.instrument.base.symbol}: spot inventory drift")
                leg.spot_balance_before = total
                if leg.position_effect == "close":
                    requested = leg.requested_qty_native or leg.native_qty
                    if requested > qty + 1e-12 or leg.native_qty > free + 1e-12:
                        raise ValueError(f"{leg.venue}: spot close exceeds owned or available inventory")
            else:
                external = float(saved["external_baseline"]) if same else float(leg.position_before_qty_native or 0)
                if (
                    same
                    and leg.position_before_qty_native is not None
                    and abs(leg.position_before_qty_native - external - qty) > 1e-10
                ):
                    raise ValueError(f"{leg.venue}: owned contract position drift")
                if leg.position_effect == "close" and leg.native_qty > abs(qty) + 1e-12:
                    raise ValueError(f"{leg.venue}: close exceeds the task's owned position")
            entries.append(
                {
                    "resource_key": key,
                    "venue": leg.venue,
                    "market_type": leg.instrument.market_type,
                    "owner": owner,
                    "task_id": task_id,
                    "qty_native": str(qty),
                    "dust_qty_native": str(dust),
                    "cost_usd": str(cost),
                    "dust_cost_usd": saved.get("dust_cost_usd", "0") if same else "0",
                    "external_baseline": str(external),
                    "pending_intent_id": intent.intent_id,
                    "uncertain": False,
                    "updated_at": time.time(),
                }
            )
        if entries:
            await self.store.reserve_execution_inventory(entries)

    async def finish(self, intent, executions, result) -> None:
        """Materialize all confirmed physical changes, then publish the final result."""
        entries = []
        fill_pnls = []
        for lex in executions:
            leg = lex.leg
            if not leg.resource_key:
                continue
            saved = await self.store.get_execution_inventory(leg.resource_key)
            if saved is None:
                raise ValueError(f"{leg.resource_key}: execution ownership is missing")
            delta = Decimal(0)
            cost = Decimal(str(leg.inventory_before_cost))
            before = Decimal(str(leg.inventory_before_qty))
            uncertain = False
            originals = []
            rows = await self.store.get_orders_for_leg(lex.leg_id)
            for row in rows:
                request = LegOrderManager.request_from_json(row.request_json)
                uncertain |= row.status == "UNKNOWN"
                if not row.snapshot_json:
                    uncertain = True
                    continue
                snapshot = LegOrderManager.snapshot_from_json(row.snapshot_json)
                qty = snapshot.filled_qty_native
                if qty is None and leg.instrument.quantity_unit == "base":
                    qty = snapshot.filled_qty_base
                if qty is None:
                    uncertain = True
                    continue
                if not snapshot.is_terminal or (
                    qty and (snapshot.avg_price is None or snapshot.filled_qty_base is None)
                ):
                    uncertain = True
                quantity = Decimal(str(qty))
                base_fee = sum(
                    (
                        Decimal(str(fee["cost"]))
                        for fee in snapshot.fees
                        if fee.get("currency") == leg.instrument.base.symbol and fee.get("cost") is not None
                    ),
                    Decimal(0),
                )
                movement = quantity if request.side == "buy" else -quantity
                if leg.instrument.market_type == "spot":
                    movement -= base_fee
                delta += movement
                if row.purpose == "original":
                    originals.append((row, request, snapshot, quantity, base_fee))
                if quantity and (snapshot.avg_price is None or snapshot.fee_usd is None):
                    uncertain = True
            current = before + delta
            if leg.instrument.market_type == "spot":
                for row, request, snapshot, quantity, base_fee in originals:
                    price = Decimal(str(snapshot.avg_price or 0))
                    if request.side == "buy":
                        cost += (quantity - base_fee) * price
                    elif before > 0:
                        unit_cost = Decimal(str(leg.inventory_before_cost)) / before
                        cost -= (quantity + base_fee) * unit_cost
                        fill_pnls.extend(
                            await self._spot_pnl_rows(row.client_order_id, unit_cost, leg.instrument.base.symbol)
                        )
                if leg.side == "buy" and originals:
                    opened_qty = sum((quantity - base_fee for _, _, _, quantity, base_fee in originals), Decimal(0))
                    opened_cost = sum(
                        (
                            (quantity - base_fee) * Decimal(str(snapshot.avg_price or 0))
                            for _, _, snapshot, quantity, base_fee in originals
                        ),
                        Decimal(0),
                    )
                    if opened_qty:
                        opened_unit_cost = opened_cost / opened_qty
                        for row in rows:
                            if row.purpose == "compensation":
                                fill_pnls.extend(
                                    await self._spot_pnl_rows(
                                        row.client_order_id, opened_unit_cost, leg.instrument.base.symbol
                                    )
                                )
                                if row.snapshot_json:
                                    snapshot = LegOrderManager.snapshot_from_json(row.snapshot_json)
                                    compensated = snapshot.filled_qty_native
                                    if compensated is None:
                                        compensated = snapshot.filled_qty_base
                                    fee_quantity = sum(
                                        Decimal(str(fee.get("cost") or 0))
                                        for fee in snapshot.fees
                                        if fee.get("currency") == leg.instrument.base.symbol
                                    )
                                    cost -= (Decimal(str(compensated or 0)) + fee_quantity) * opened_unit_cost
                if result["status"] == "ROLLED_BACK":
                    cost = Decimal(str(leg.inventory_before_cost))
                if current < Decimal("-1e-10"):
                    uncertain = True
            elif leg.position_effect == "close" and before:
                cost *= abs(current / before)
            else:
                cost += sum(
                    Decimal(str(leg.instrument.quote_notional(float(quantity), snapshot.avg_price)))
                    for _, _, snapshot, quantity, _ in originals
                    if quantity and snapshot.avg_price is not None
                )
                if result["status"] == "ROLLED_BACK":
                    cost = Decimal(str(leg.inventory_before_cost))
            dust = Decimal(str(leg.inventory_before_dust))
            dust_cost = Decimal(saved.get("dust_cost_usd", "0"))
            if (
                leg.instrument.market_type == "spot"
                and leg.position_effect == "close"
                and not uncertain
                and lex.error is None
                and result["status"] in ("ALL_FILLED", "RESIDUAL_DUST")
            ):
                remaining = max(Decimal(0), Decimal(str(leg.requested_qty_native or leg.native_qty)) + delta)
                if remaining > Decimal("1e-12"):
                    if is_untradeable_dust(leg.instrument, float(remaining), leg.reference_price):
                        dust += remaining
                        current -= remaining
                        if before:
                            transferred_cost = remaining * Decimal(str(leg.inventory_before_cost)) / before
                            cost -= transferred_cost
                            dust_cost += transferred_cost
                        result["status"] = "RESIDUAL_DUST"
                    else:
                        result["status"] = "ROLLED_BACK_FAILED"
                        result["reason"] = "spot close left a tradable requested quantity"
            if uncertain and result["status"] in ("ALL_FILLED", "RESIDUAL_DUST"):
                result["status"] = "ROLLED_BACK_FAILED"
                result["reason"] = "execution inventory or fee facts are incomplete"
            entry = dict(
                saved,
                qty_native=str(current),
                cost_usd=str(max(Decimal(0), cost)),
                dust_qty_native=str(dust),
                dust_cost_usd=str(dust_cost),
                uncertain=uncertain,
                pending_intent_id=None,
                updated_at=time.time(),
            )
            entries.append(entry)
            for item in result.get("legs", []):
                if item["leg_id"] == lex.leg_id:
                    item.update(owned_qty_native=str(current), dust_qty_native=str(dust))
                    if leg.instrument.market_type == "spot" and leg.position_effect == "close":
                        item["remaining_requested_qty_native"] = (
                            None
                            if uncertain
                            else str(max(Decimal(0), Decimal(str(leg.requested_qty_native or leg.native_qty)) + delta))
                        )
        await self.store.finish_execution(intent.intent_id, result, entries, fill_pnls)

    async def _spot_pnl_rows(self, client_order_id, unit_cost, base) -> list[ExecutionPnlRow]:
        fills = await self.store.get_order_fills(client_order_id=client_order_id)
        rows = []
        for fill in fills:
            fees = json.loads(fill.fees_json)
            base_fee = sum(
                (
                    Decimal(str(fee["cost"]))
                    for fee in fees
                    if fee.get("currency") == base and fee.get("cost") is not None
                ),
                Decimal(0),
            )
            gross = (Decimal(fill.price) - unit_cost) * (Decimal(fill.qty_native) + base_fee)
            rows.append(ExecutionPnlRow(client_order_id=client_order_id, trade_id=fill.trade_id, pnl_usd=str(gross)))
        return rows
