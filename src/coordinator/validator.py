"""
Validator: pre-flight checks before any orders are sent. NO side effects (pure reads).

Checks per leg:
- Instrument listing_status is "trading"
- Account balance >= required (notional for spot; notional/leverage for perp)
- Quantity respects min_qty and qty_step
"""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.exchange.account_type import account_type_params

from .leg_context import validate_leg_position

if TYPE_CHECKING:
    from src.exchange.base import BaseExchange

    from .plan import Plan
    from .timing import TimingCollector


@dataclass
class ValidationResult:
    is_valid: bool
    failures: list[tuple[str, str]]  # [(venue, reason), ...]


class Validator:
    """Pre-flight checks executed concurrently across all legs in a Plan.

    Pure read-only — makes no state changes and sends no orders.
    """

    def __init__(self, exchanges: dict[str, BaseExchange]):
        self._exchanges = exchanges

    async def fetch_balances(
        self,
        venues: list[str],
        market_type: str = "spot",
    ) -> dict[tuple[str, str], dict | Exception]:
        """Pre-fetch balances for the given venues/account type concurrently.

        Prefer validate(plan) for live execution: it knows each leg's actual
        market_type and fetches the matching exchange account.
        """
        tasks = {}
        params = account_type_params(market_type)
        balance_type = params["type"]
        for venue in venues:
            exchange = self._exchanges.get(venue)
            if exchange is not None:
                tasks[(venue, balance_type)] = exchange.fetch_balance(params=params)
        if not tasks:
            return {}
        results = await asyncio.gather(*tasks.values(), return_exceptions=True)
        return dict(zip(tasks.keys(), results, strict=True))

    async def validate(
        self,
        plan: Plan,
        timing: TimingCollector | None = None,
        prefetched_balances: dict[tuple[str, str], dict | Exception] | None = None,
    ) -> ValidationResult:
        results = await asyncio.gather(
            *(
                self._validate_leg(leg, leg.leverage, timing=timing, prefetched_balances=prefetched_balances)
                for leg in plan.legs
            ),
            return_exceptions=True,
        )
        failures: list[tuple[str, str]] = []
        for leg, result in zip(plan.legs, results, strict=True):
            if isinstance(result, Exception):
                failures.append((leg.venue, f"validation error: {result}"))
            elif isinstance(result, list):
                failures.extend(result)
        return ValidationResult(is_valid=(len(failures) == 0), failures=failures)

    async def _validate_leg(
        self,
        leg: Plan.legs[0],
        leverage: int = 1,
        timing: TimingCollector | None = None,
        prefetched_balances: dict[tuple[str, str], dict | Exception] | None = None,
    ) -> list[tuple[str, str]]:
        """Returns a list of (venue, reason) failure tuples for this leg."""
        failures: list[tuple[str, str]] = []

        inst = leg.instrument
        venue = leg.venue

        # 1. Listing status (CPU)
        if inst.listing_status != "trading":
            failures.append((venue, f"{inst.venue_symbol} is not trading (status: {inst.listing_status})"))

        # 2. Exchange present
        exchange = self._exchanges.get(venue)
        if exchange is None:
            failures.append((venue, f"no exchange configured for venue {venue}"))
            return failures  # cannot check balance without exchange

        # 3. Quantity rules (CPU)
        if leg.native_qty <= 0:
            failures.append((venue, "planned qty is zero or negative"))
        elif leg.native_qty < inst.min_qty:
            failures.append((venue, f"qty {leg.native_qty} below min_qty {inst.min_qty}"))

        capabilities = exchange.order_capabilities(inst)
        if inst.market_type == "perp" and capabilities.has_position_validation:
            try:
                account = await exchange.fetch_order_account(inst)
                if not math.isfinite(account.timestamp) or abs(time.time() - account.timestamp) > 10:
                    raise ValueError("invalid or stale account snapshot")
                if (
                    account.position_mode != "oneway"
                    or account.margin_mode != "single_asset"
                    or account.is_portfolio_margin
                ):
                    raise ValueError("requires a standard one-way, single-asset account")
                position = await validate_leg_position(exchange, leg)
                if inst.max_leverage is not None and leg.leverage > inst.max_leverage:
                    raise ValueError(f"leverage {leg.leverage}x exceeds maximum {inst.max_leverage}x")
                if leg.position_effect == "close":
                    return failures
                settlement = inst.settlement_asset or inst.quote
                mark = position.mark_price or leg.reference_price
                conservative_price = min(mark, leg.reference_price) * 0.995
                required = inst.required_margin(leg.planned_notional_usd, leg.leverage, price=conservative_price)
                fee = leg.estimated_fee_usd / conservative_price if inst.is_inverse else leg.estimated_fee_usd
                available = account.available.get(settlement.symbol, 0.0)
                if not math.isfinite(available):
                    raise ValueError("invalid available margin")
                if available < required + fee:
                    raise ValueError(
                        f"insufficient {settlement.symbol} margin: need {required + fee}, have {available}"
                    )
                after = abs(position.qty_native) + leg.native_qty
                if (
                    position.max_notional_quote is not None
                    and inst.quote_notional(after, mark) > position.max_notional_quote
                ):
                    raise ValueError("position would exceed the current leverage tier")
            except Exception as exc:
                failures.append((venue, f"position/account validation failed: {exc}"))
            return failures
        if (leg.position_effect == "close" and inst.market_type == "perp") or inst.is_inverse:
            failures.append((venue, "contract execution requires position/account validation"))
            return failures

        # 4. Balance check — the account type must match the order account.
        balance_params = exchange.account_params(inst)
        balance_key = (venue, balance_params["type"])
        # A legacy prefetch is usable only when it identifies this exact account.
        if len(balance_params) > 1:
            balance_key = (venue, tuple(sorted(balance_params.items())))
        if prefetched_balances and balance_key in prefetched_balances:
            balance_or_exc = prefetched_balances[balance_key]
            if isinstance(balance_or_exc, BaseException):
                failures.append((venue, f"failed to fetch balance: {balance_or_exc}"))
                return failures
            balance = balance_or_exc
            if timing:
                leg_t = timing.ensure_leg("validate", venue)
                leg_t["balance_fetch_ms"] = 0.0
        else:
            if timing:
                timing.mark(f"validate.{venue}.balance_fetch")
            try:
                balance = await exchange.fetch_balance(params=balance_params)
            except Exception as e:
                if timing:
                    timing.pop(f"validate.{venue}.balance_fetch")
                failures.append((venue, f"failed to fetch balance: {e}"))
                return failures
            if timing:
                leg_t = timing.ensure_leg("validate", venue)
                leg_t["balance_fetch_ms"] = timing.pop(f"validate.{venue}.balance_fetch")

        if timing:
            timing.mark(f"validate.{venue}.cpu")

        free = balance.get("free", {})
        quote_asset = inst.quote.symbol
        available = free.get(quote_asset, 0.0)

        margin_required = inst.required_margin(leg.planned_notional_usd, leverage)
        if inst.market_type == "spot" and leg.side == "sell":
            quote_asset = inst.base.symbol
            available = free.get(quote_asset, 0.0)
            margin_required = leg.native_qty

        # Perp-specific validation: free margin + leverage feasibility.
        if inst.market_type == "perp":
            try:
                margin_balance = await exchange.fetch_free_margin(params=balance_params)
                margin_free = margin_balance.get("free", {})
                available = margin_free.get(quote_asset, available)
            except NotImplementedError:
                pass  # fall back to regular balance check
            except Exception as e:
                failures.append((venue, f"failed to fetch free margin: {e}"))
                # Fall through — continue to leverage check and timing cleanup

            if inst.max_leverage is not None and inst.max_leverage > 0 and leverage > inst.max_leverage:
                failures.append((venue, f"leverage {leverage}x exceeds max {inst.max_leverage}x"))

        if available < margin_required:
            failures.append((venue, f"insufficient balance: need ${margin_required:.2f}, have ${available:.2f}"))

        if timing:
            leg_t["cpu_ms"] = timing.pop(f"validate.{venue}.cpu")

        return failures
