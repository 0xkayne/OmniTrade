"""
RiskValidator: pre-execution guardrails. Read-only except for rate-limit counter.

Checks (each independently configurable):
- max_notional_per_intent: rejects single intents above a USD cap
- daily_loss_limit: rejects if cumulative PnL today is below a negative threshold
- max_venue_exposure: rejects if any venue has too much filled-but-uncompensated notional
- rate_limit: rejects if too many intents are submitted within a sliding window
"""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from src.exchange.base import BaseExchange

    from .intent import Intent
    from .plan import Plan


@dataclass
class RiskResult:
    is_allowed: bool
    failures: list[str] = field(default_factory=list)


class RiskValidator:
    """Pre-execution risk checks. One instance per Orchestrator lifetime."""

    def __init__(
        self, store: Any, risk_config: dict[str, Any] | None = None, *, exchanges: dict[str, BaseExchange] | None = None
    ):
        self._store = store
        self._exchanges = exchanges or {}
        cfg = risk_config or {}

        self._max_notional: float | None = cfg.get("max_notional_per_intent")
        self._daily_loss_limit: float | None = cfg.get("daily_loss_limit_usd")
        self._max_venue_exposure: float | None = cfg.get("max_venue_exposure_usd")

        rl = cfg.get("rate_limit", {}) or {}
        self._rate_max_orders: int | None = rl.get("max_orders")
        self._rate_window: float = float(rl.get("window_seconds", 60))
        for name, value in (
            ("max_notional_per_intent", self._max_notional),
            ("daily_loss_limit_usd", self._daily_loss_limit),
            ("max_venue_exposure_usd", self._max_venue_exposure),
        ):
            if value is not None and (isinstance(value, bool) or not math.isfinite(value) or value < 0):
                raise ValueError(f"{name} must be nonnegative and finite, or null")
        if self._rate_max_orders is not None and (type(self._rate_max_orders) is not int or self._rate_max_orders <= 0):
            raise ValueError("rate_limit.max_orders must be a positive integer, or null")
        if not math.isfinite(self._rate_window) or self._rate_window <= 0:
            raise ValueError("rate_limit.window_seconds must be positive and finite")

    async def check(self, intent: Intent, plan: Plan, *, reserve_admission: bool = True) -> RiskResult:
        failures: list[str] = []

        # 1. Max notional per intent
        notional = (
            intent.total_notional_usd
            if intent.total_notional_usd is not None
            else sum(leg.planned_notional_usd for leg in plan.legs)
        )
        if self._max_notional is not None and notional > self._max_notional:
            failures.append(f"notional ${notional:,.2f} exceeds max ${self._max_notional:,.2f} per intent")

        # 2. Daily loss limit
        if self._daily_loss_limit is not None and intent.position_effect != "close":
            if await self._store.has_incomplete_order_accounting():
                failures.append("daily execution PnL is incomplete; new exposure is not permitted")
            daily_pnl = await self._store.get_daily_pnl()
            if daily_pnl is not None and daily_pnl < -self._daily_loss_limit:
                failures.append(f"daily PnL ${daily_pnl:,.2f} exceeds loss limit -${self._daily_loss_limit:,.2f}")

        # 3. Max venue exposure (deduped + parallelized)
        if self._max_venue_exposure is not None and intent.position_effect != "close":
            venues = sorted({leg.venue for leg in plan.legs})
            exposures = await asyncio.gather(
                *(self._venue_exposure(v, plan) for v in venues),
                return_exceptions=True,
            )
            venue_exp_map = dict(zip(venues, exposures, strict=True))
            for leg in plan.legs:
                venue_exposure = venue_exp_map[leg.venue]
                if isinstance(venue_exposure, BaseException):
                    failures.append(f"venue {leg.venue} exposure query failed: {venue_exposure}")
                elif venue_exposure is not None and venue_exposure > self._max_venue_exposure:
                    failures.append(
                        f"venue {leg.venue} exposure ${venue_exposure:,.2f} exceeds max ${self._max_venue_exposure:,.2f}"
                    )

        # The execution lock serializes this durable counter across CLI processes.
        if self._rate_max_orders is not None and not await self._store.record_execution_admission(
            self._rate_max_orders, self._rate_window, reserve=reserve_admission and not failures
        ):
            failures.append(f"rate limit: {self._rate_max_orders} orders per {self._rate_window:.0f}s")

        return RiskResult(is_allowed=(len(failures) == 0), failures=failures)

    async def _venue_exposure(self, venue: str, plan: Plan) -> float | None:
        exchange = self._exchanges.get(venue)
        legs = [leg for leg in plan.legs if leg.venue == venue]
        incoming = sum(leg.planned_notional_usd for leg in legs)
        if exchange is None:
            return (await self._store.get_venue_exposure(venue) or 0.0) + incoming
        instruments = {inst.venue_symbol: inst for inst in await exchange.list_markets()}
        if not any(
            inst.market_type == "perp" and exchange.order_capabilities(inst).has_position_validation
            for inst in instruments.values()
        ):
            return (await self._store.get_venue_exposure(venue) or 0.0) + incoming
        positions = await exchange.fetch_order_positions()
        total = await self._store.get_venue_exposure(venue, market_type="spot") or 0.0
        for position in positions:
            if not all(math.isfinite(value) for value in (position.qty_native, position.timestamp)):
                raise ValueError(f"{venue}: invalid exposure snapshot")
            if abs(time.time() - position.timestamp) > 10:
                raise ValueError(f"{venue}: stale exposure snapshot")
            if not position.qty_native:
                continue
            inst = instruments.get(position.symbol)
            if inst is None or not math.isfinite(position.mark_price) or position.mark_price <= 0:
                raise ValueError(f"{venue}: cannot value an existing position")
            total += inst.quote_notional(abs(position.qty_native), position.mark_price)
        # Opens are restricted to adding same-direction exposure by position validation.
        return total + incoming
