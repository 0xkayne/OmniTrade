"""
Planner: selects Instruments, fetches Quotes, computes estimated fill/slippage/fee,
and compares against user-supplied thresholds. NO side effects (pure reads).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

from src.market.quote import EstimatedFill

from .plan import Plan, PlannedLeg
from .protection import compute_leg_qty

if TYPE_CHECKING:
    from src.exchange.base import BaseExchange
    from src.market.instrument import Instrument
    from src.market.quote_fetcher import QuoteFetcher
    from src.market.registry import InstrumentRegistry

    from .intent import Intent
    from .timing import TimingCollector


class _PlanCandidate(NamedTuple):
    venue: str
    split_ratio: float
    instrument: Instrument
    leg_product: str
    leg_side: str
    leg_leverage: int


class Planner:
    """Given an Intent, produce a Plan by:
    1. For each venue in intent.split:
       a. Find one instrument via registry.find_one()
       b. Fetch a Quote
       c. Compute notional, qty, estimated fill, fee, and thresholds
    2. Build Plan with legs, rejected venues, aggregate stats, is_acceptable flag.

    This class has NO side effects — it only reads from the registry and fetcher.
    """

    def __init__(
        self,
        registry: InstrumentRegistry,
        quote_fetcher: QuoteFetcher,
        exchanges: dict[str, BaseExchange] | None = None,
    ):
        self._registry = registry
        self._quote_fetcher = quote_fetcher
        self._exchanges = exchanges or {}

    async def plan(self, intent: Intent, timing: TimingCollector | None = None) -> Plan:
        legs: list[PlannedLeg] = []
        rejected_venues: list[tuple[str, str]] = []
        rejection_reasons: list[str] = []

        # Phase 1: resolve instruments for all venues (CPU-only, sequential).
        phase1: list[_PlanCandidate] = []
        explicit = {leg.instrument.venue: leg for leg in intent.legs}
        for venue, split_ratio in intent.split.items():
            lc = intent.get_leg_config(venue)
            leg_product = lc.resolve_product(intent.product)
            leg_side = lc.resolve_side(intent.side)
            leg_leverage = lc.resolve_leverage(intent.leverage)
            requested = explicit.get(venue)
            if requested:
                leg_product, leg_side, leg_leverage = (
                    requested.instrument.market_type,
                    requested.side,
                    requested.leverage,
                )

            instrument = self._registry.find_one(
                base=intent.base,
                venue=venue,
                market_type=leg_product,
                quote_preference=intent.quote_preference,
                contract_type=lc.resolve_contract_type(intent.contract_type) if leg_product == "perp" else None,
                settlement_asset=lc.resolve_settlement_asset(intent.settlement_asset)
                if leg_product == "perp"
                else None,
            )
            if requested:
                instrument = next(
                    (
                        item
                        for item in self._registry.list_instruments()
                        if item.instrument_key == requested.instrument.instrument_key
                    ),
                    None,
                )
                if instrument is not None and any(
                    getattr(instrument, key) != getattr(requested.instrument, key)
                    for key in ("contract_size", "is_inverse", "quantity_unit", "qty_step", "price_step")
                ):
                    instrument = None
            if instrument is None:
                rejected_venues.append((venue, f"no instrument for base={intent.base} market={leg_product}"))
                continue
            phase1.append(
                _PlanCandidate(
                    venue=venue,
                    split_ratio=split_ratio,
                    instrument=instrument,
                    leg_product=leg_product,
                    leg_side=leg_side,
                    leg_leverage=leg_leverage,
                )
            )

        # Phase 2: fetch quotes for all resolved instruments concurrently.
        instruments = [c.instrument for c in phase1]
        if timing:
            timing.mark("plan.quote_fetch")
        quotes = await self._quote_fetcher.fetch_many(instruments)
        if timing:
            total_fetch_ms = timing.pop("plan.quote_fetch")
            # Distribute fetch time evenly across legs — we cannot perfectly
            # attribute the concurrent I/O to individual venues.
            n = len(instruments)
            per_leg_fetch = total_fetch_ms / n if n else 0.0

        # Phase 3: compute notional, qty, thresholds per venue (CPU, sequential).
        for c, quote in zip(phase1, quotes, strict=True):
            venue, split_ratio, instrument = c.venue, c.split_ratio, c.instrument
            leg_side, leg_leverage = c.leg_side, c.leg_leverage

            if timing:
                leg_t = timing.ensure_leg("plan", venue)
                leg_t["quote_fetch_ms"] = per_leg_fetch

            if quote is None:
                rejected_venues.append((venue, f"failed to fetch orderbook for {instrument.venue_symbol}"))
                continue
            if quote.mid_price <= 0:
                rejected_venues.append((venue, f"empty orderbook for {instrument.venue_symbol} on {venue}"))
                continue

            try:
                quote.validate(intent.max_quote_age_ms, intent.max_spread_pct)
                if instrument.quote.symbol not in ("USD", "USDT", "USDC"):
                    raise ValueError("USD sizing requires USD/USDT/USDC quote")
                if instrument.is_inverse and (
                    instrument.quantity_unit != "contracts"
                    or instrument.quote.symbol != "USD"
                    or instrument.settlement_asset != instrument.base
                ):
                    raise ValueError("inverse execution requires USD face value and base-asset settlement")
            except ValueError as exc:
                rejected_venues.append((venue, str(exc)))
                continue

            if timing:
                timing.mark(f"plan.{venue}.cpu")
            position = None
            requested = explicit.get(venue)
            try:
                notional = self._compute_notional(intent.total_notional_usd or 0, split_ratio)
                if requested:
                    if requested.quantity_native is not None:
                        quantity = requested.quantity_native
                        qty_native = compute_leg_qty(instrument, quantity)
                        if abs(qty_native - requested.quantity_native) > 1e-12 and not (
                            instrument.market_type == "spot" and requested.position_effect == "close"
                        ):
                            raise ValueError("quantity_native does not satisfy the venue quantity step")
                        notional = instrument.quote_notional(qty_native, quote.mid_price)
                    else:
                        notional = requested.notional_usd
                        sizing_price = quote.mid_price
                        if requested.side == "buy":
                            sizing_price *= (
                                1 + (intent.max_slippage_pct if intent.max_slippage_pct is not None else 0.5) / 100
                            )
                            if requested.limit_price is not None:
                                sizing_price = min(sizing_price, requested.limit_price)
                        qty_native = compute_leg_qty(
                            instrument, instrument.native_qty_from_notional(notional, sizing_price)
                        )
                elif intent.close_all:
                    exchange = self._exchanges.get(venue)
                    if exchange is None or not exchange.order_capabilities(instrument).has_position_validation:
                        raise ValueError(f"{venue}: close_all requires position validation")
                    position = await exchange.fetch_order_position(instrument)
                    qty_native = abs(position.qty_native)
                    notional = instrument.quote_notional(qty_native, quote.mid_price)
                    if intent.total_notional_usd is not None and notional > intent.total_notional_usd:
                        raise ValueError("close_all position exceeds the supplied notional cap")
                elif intent.quantity_native is not None:
                    qty_native = intent.quantity_native
                    if abs(compute_leg_qty(instrument, qty_native) - qty_native) > 1e-12 and not (
                        instrument.market_type == "spot" and intent.position_effect == "close"
                    ):
                        raise ValueError("quantity_native does not satisfy the venue quantity step")
                    if instrument.quote_notional(qty_native, quote.mid_price) > notional + 1e-8:
                        raise ValueError("quantity_native exceeds total_notional_usd cap")
                else:
                    qty_native = compute_leg_qty(
                        instrument, instrument.native_qty_from_notional(notional, quote.mid_price)
                    )
                requested_qty_native = requested.quantity_native if requested else intent.quantity_native
                if instrument.market_type == "spot" and intent.position_effect == "close":
                    requested_qty_native = requested_qty_native or qty_native
                    quantity = requested_qty_native
                    if self._exchanges[venue].order_capabilities(instrument).spot_sell_fee_in_base:
                        quantity /= 1 + instrument.taker_fee_rate
                    qty_native = compute_leg_qty(instrument, quantity)
                    notional = instrument.quote_notional(qty_native, quote.mid_price)
            except Exception as exc:
                reason = (
                    str(exc)
                    if isinstance(exc, (ValueError, NotImplementedError))
                    else f"position query failed ({type(exc).__name__})"
                )
                rejected_venues.append((venue, reason))
                continue

            if instrument.min_notional > 0 and notional < instrument.min_notional:
                rejected_venues.append(
                    (
                        venue,
                        f"notional ${notional:.2f} below {venue} minimum "
                        f"{instrument.min_notional:.2f} {instrument.quote.symbol} "
                        f"for {instrument.venue_symbol}",
                    )
                )
                if timing:
                    timing.pop(f"plan.{venue}.cpu")
                continue

            qty_base = instrument.base_equivalent(qty_native, quote.mid_price)

            if qty_native <= 0:
                rejected_venues.append(
                    (
                        venue,
                        f"notional ${notional:.2f} too small for {instrument.venue_symbol} "
                        f"(qty_step={instrument.qty_step}, min_qty={instrument.min_qty}, "
                        f"mid_price=${quote.mid_price:.2f})",
                    )
                )
                if timing:
                    timing.pop(f"plan.{venue}.cpu")
                continue

            estimated_fill = quote.estimate_fill(qty_native, leg_side)
            if not estimated_fill.filled_fully:
                rejected_venues.append((venue, f"insufficient depth for {qty_native} {instrument.quantity_unit}"))
                if timing:
                    timing.pop(f"plan.{venue}.cpu")
                continue

            estimated_base = instrument.base_equivalent(qty_native, estimated_fill.avg_price)
            estimated_fee_usd = (
                instrument.quote_notional(qty_native, estimated_fill.avg_price) * instrument.taker_fee_rate
            )
            estimated_cost_usd = (
                max(0.0, estimated_fill.slippage_pct) / 100 * quote.mid_price * estimated_base + estimated_fee_usd
            )

            threshold_violations = self._check_thresholds(
                venue=venue,
                estimated_fill=estimated_fill,
                estimated_fee_usd=estimated_fee_usd,
                funding_rate=quote.funding_rate,
                intent=intent,
            )
            if threshold_violations:
                rejected_venues.append((venue, "; ".join(threshold_violations)))
                if timing:
                    timing.pop(f"plan.{venue}.cpu")
                continue

            leg = PlannedLeg(
                venue=venue,
                instrument=instrument,
                quote_matched=instrument.quote.symbol,
                planned_notional_usd=notional,
                planned_qty_base=qty_base,
                planned_qty_native=qty_native,
                position_before_qty_native=position.qty_native if position else None,
                position_entry_price=position.entry_price if position else None,
                position_effect=intent.position_effect,
                estimated_fill=estimated_fill,
                estimated_fee_usd=estimated_fee_usd,
                side=leg_side,
                reference_price=quote.mid_price,
                quote_fetched_at=quote.fetched_at,
                quote_source=quote.source,
                estimated_spread_pct=quote.spread_pct,
                estimated_cost_usd=estimated_cost_usd,
                leverage=leg_leverage,
                request_leg_id=requested.leg_id if requested else "",
                limit_price=requested.limit_price if requested else None,
                requested_qty_native=requested_qty_native,
                notional_cap_usd=requested.notional_usd if requested and requested.side == "buy" else None,
                owner=intent.owner,
                task_id=intent.task_id,
                funding_rate=quote.funding_rate,
                next_funding_time=quote.next_funding_time,
                selection_log=[
                    {
                        "quote_preference": intent.quote_preference,
                        "selected": instrument.quote.symbol,
                        "mid_price": quote.mid_price,
                    }
                ],
            )
            legs.append(leg)

            if timing:
                leg_t["cpu_ms"] = timing.pop(f"plan.{venue}.cpu")

        if not legs:
            rejection_reasons.append("no legs could be planned")

        if intent.schema_version == 2 and len(legs) > 1:
            from decimal import Decimal

            quantities = {
                Decimal(str(leg.instrument.contract_size)) * Decimal(str(leg.native_qty))
                if leg.instrument.quantity_unit == "contracts"
                else Decimal(str(leg.native_qty))
                for leg in legs
            }
            if any(leg.instrument.is_inverse for leg in legs) or len(quantities) != 1:
                rejection_reasons.append("multi-leg execution requires exactly matched linear base quantities")
        # Aggregate stats
        if legs:
            total_notional = sum(leg.planned_notional_usd for leg in legs)
            weighted_price_sum = sum(leg.estimated_fill.avg_price * leg.planned_notional_usd for leg in legs)
            aggregate_avg_price = weighted_price_sum / total_notional if total_notional > 0 else 0.0
            aggregate_fee = sum(leg.estimated_fee_usd for leg in legs)
        else:
            aggregate_avg_price = 0.0
            aggregate_fee = 0.0

        for venue, reason in rejected_venues:
            rejection_reasons.append(f"{venue}: {reason}")

        if intent.max_fee_usd is not None and aggregate_fee > intent.max_fee_usd:
            rejection_reasons.append(f"aggregate fee ${aggregate_fee:.4f} exceeds ${intent.max_fee_usd}")
        total_cost = sum(leg.estimated_cost_usd for leg in legs)
        if intent.max_total_cost_usd is not None and total_cost > intent.max_total_cost_usd:
            rejection_reasons.append(f"aggregate cost ${total_cost:.4f} exceeds ${intent.max_total_cost_usd}")
        is_acceptable = len(legs) > 0 and not rejection_reasons

        return Plan(
            intent=intent,
            legs=legs,
            rejected_venues=rejected_venues,
            aggregate_estimated_avg_price=aggregate_avg_price,
            aggregate_estimated_fee_usd=aggregate_fee,
            is_acceptable=is_acceptable,
            rejection_reasons=rejection_reasons,
        )

    @staticmethod
    def _compute_notional(total: float, split_ratio: float) -> float:
        return total * split_ratio

    @staticmethod
    def _check_thresholds(
        venue: str,
        estimated_fill: EstimatedFill,
        estimated_fee_usd: float,
        funding_rate: float | None,
        intent: Intent,
    ) -> list[str]:
        violations: list[str] = []

        if intent.max_slippage_pct is not None and estimated_fill.slippage_pct > intent.max_slippage_pct:
            violations.append(f"slippage {estimated_fill.slippage_pct:.4f}% exceeds max {intent.max_slippage_pct}%")

        if intent.max_fee_usd is not None and estimated_fee_usd > intent.max_fee_usd:
            violations.append(f"fee ${estimated_fee_usd:.2f} exceeds max ${intent.max_fee_usd:.2f}")

        if intent.max_funding_rate_pct is not None and funding_rate is not None:
            funding_pct = funding_rate * 100
            if funding_pct > intent.max_funding_rate_pct:
                violations.append(f"funding rate {funding_pct:.4f}% exceeds max {intent.max_funding_rate_pct}%")

        return violations
