"""Typed execution facts shared by functional modules and compatibility APIs."""

from typing import TypedDict


class IntentLegResult(TypedDict, total=False):
    leg_id: str
    venue: str
    instrument_venue_symbol: str
    market_type: str
    side: str
    status: str
    client_order_id: str
    order_id: str | None
    planned_qty_native: str
    filled_qty_native: str | None
    filled_amount: float
    quantity_unit: str
    avg_price: float | None
    fee: float | None
    has_complete_fees: bool
    remaining_requested_qty_native: str | None
    owned_qty_native: str
    dust_qty_native: str
    error: str | None


class IntentResult(TypedDict, total=False):
    schema_version: int
    owner: str
    task_id: str
    run_id: str
    intent_id: str
    status: str
    legs: list[IntentLegResult]
    completed_at: str  # UTC ISO timestamp persisted with the terminal result; never query time.
    reason: str
    is_duplicate: bool
    residual_exposure_usd: float | None
