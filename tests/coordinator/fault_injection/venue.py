"""A venue whose order state survives the death of the process that submitted to it.

Real exchanges keep orders after the bot crashes. MockExchange keeps them in memory, so a
killed worker would take the simulated venue with it. This subclass writes its state to a
file after every change and can terminate the process at a named checkpoint, which models
a crash without running any ``finally`` block or flushing any buffer.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from src.exchange.mock import MockExchange

CRASH_EXIT_CODE = 137
PERSISTED_ATTRIBUTES = (
    "_orders",
    "_order_counter",
    "_orderbooks",
    "_balances",
    "_balances_by_type",
    "_applied_fills",
)


def crash_here(point: str, active: str | None) -> None:
    if point == active:
        os._exit(CRASH_EXIT_CODE)


class DurableVenue(MockExchange):
    def __init__(self, state_path: Path, crash_point: str | None = None):
        super().__init__("binance")
        self.state_path = state_path
        self.crash_point = crash_point
        if state_path.exists():
            state = json.loads(state_path.read_text())
            for attribute in PERSISTED_ATTRIBUTES:
                setattr(self, attribute, state[attribute])

    def save(self) -> None:
        state = {attribute: getattr(self, attribute) for attribute in PERSISTED_ATTRIBUTES}
        temporary = self.state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, sort_keys=True))
        os.replace(temporary, self.state_path)

    def venue_orders(self) -> list[dict]:
        return list(self._orders.values())

    async def create_order(self, symbol, order_type, side, amount, price=None, params=None):
        crash_here("before_venue_accept", self.crash_point)
        order = await super().create_order(symbol, order_type, side, amount, price, params)
        self.save()
        crash_here("after_venue_accept", self.crash_point)
        return order

    async def fetch_order(self, order_id, symbol, params=None):
        order = await super().fetch_order(order_id, symbol, params)
        self.save()
        return order
