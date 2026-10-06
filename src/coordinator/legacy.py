"""Read-only inspection of persisted orders from the former arbitrage executor."""

from dataclasses import dataclass


@dataclass(frozen=True)
class LegacyOrderInspection:
    symbol: str
    side: str
    quantity_native: float
    client_order_id: str
    product: str
    reduce_only: bool = False
