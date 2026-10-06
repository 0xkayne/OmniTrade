"""HedgedPositionManager — lifecycle management for delta-neutral funding-rate arb positions.

Each position is a pair of opposing legs (long on one venue, short on another)
that together are delta-neutral and earn the funding rate spread.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
from typing import Literal

from src.market.pair_matcher import CrossVenuePair

PositionStatus = Literal["OPEN", "CLOSING", "CLOSED"]


@dataclass
class HedgedPosition:
    """A delta-neutral cross-venue funding rate arbitrage position."""

    position_id: str
    pair: CrossVenuePair
    intent_open: str
    leg_long_id: str
    leg_short_id: str
    notional_per_leg: float
    opened_at: float
    rate_at_open_a: float | None
    rate_at_open_b: float | None
    status: PositionStatus = "OPEN"
    intent_close: str | None = None


class HedgedPositionManager:
    """Tracks and manages hedged cross-venue positions.

    Business lifecycle rows link to the coordinator's executed legs. Native
    quantities, actual instrument metadata and ownership remain L2 facts.
    """

    def __init__(self, store):
        self._store = store

    def running(self):
        """Prevent two funding daemons from progressing the same business tasks."""
        return self._store.task_lock("arbitrage.funding", "runner")

    async def record_open(
        self,
        pair: CrossVenuePair,
        notional_per_leg: float,
        intent_id: str,
        leg_long_id: str,
        leg_short_id: str,
        rate_a: float | None = None,
        rate_b: float | None = None,
    ) -> str:
        """Record a newly opened hedged position. Returns position_id."""
        position_id = f"hp-{uuid.uuid4().hex[:12]}"
        await self._store.create_hedged_position(
            position_id=position_id,
            base=pair.base,
            venue_long=pair.venue_a,
            venue_short=pair.venue_b,
            notional_usd=notional_per_leg,
            intent_open=intent_id,
            leg_long_id=leg_long_id,
            leg_short_id=leg_short_id,
            rate_a=rate_a,
            rate_b=rate_b,
        )
        return position_id

    async def restore_open_position(self, pair: CrossVenuePair, task_id: str, get_position) -> bool:
        """Repair a missing business record after L2 completed before a process exit."""
        from src.coordinator.leg_context import deserialize_leg_context

        inventory = [
            await get_position("arbitrage.funding", task_id, inst) for inst in (pair.instrument_a, pair.instrument_b)
        ]
        if not any(
            item
            and (
                float(item["qty_native"])
                or item.get("uncertain")
                or item.get("pending_intent_id")
                or float(item.get("dust_qty_native", 0))
            )
            for item in inventory
        ):
            return False
        if any(
            not item or item.get("uncertain") or item.get("pending_intent_id") or float(item.get("dust_qty_native", 0))
            for item in inventory
        ):
            raise ValueError(f"{task_id}: owned execution is incomplete; recover L2 before continuing")
        signed = [float(item["qty_native"]) for item in inventory]
        if any(not isfinite(value) or value == 0 for value in signed) or (signed[0] > 0) == (signed[1] > 0):
            raise ValueError(f"{task_id}: owned quantities are not an opposing hedge; explicit recovery required")
        base = [
            instrument.base_equivalent(abs(value), 1)
            for instrument, value in zip((pair.instrument_a, pair.instrument_b), signed, strict=True)
        ]
        if abs(base[0] - base[1]) > 1e-12:
            raise ValueError(f"{task_id}: owned hedge quantities are unmatched; explicit recovery required")
        rows = await self._store.list_owned_intents("arbitrage.funding", task_id)
        for row in reversed(rows):
            if row.status != "ALL_FILLED":
                continue
            legs = await self._store.get_legs_for_intent(row.intent_id)
            if len(legs) != 2 or any(not leg.execution_context_json for leg in legs):
                continue
            contexts = [(leg, deserialize_leg_context(leg.execution_context_json)) for leg in legs]
            expected_sides = {
                instrument.instrument_key: "buy" if value > 0 else "sell"
                for instrument, value in zip((pair.instrument_a, pair.instrument_b), signed, strict=True)
            }
            if {context.instrument.instrument_key: context.side for _, context in contexts} != expected_sides:
                raise ValueError(
                    f"{task_id}: saved execution does not match owned instruments; explicit recovery required"
                )
            if any(context.position_effect != "open" for _, context in contexts):
                raise ValueError(f"{task_id}: inventory remains after its latest close; explicit recovery required")
            long = next(((leg, context) for leg, context in contexts if context.side == "buy"), None)
            short = next(((leg, context) for leg, context in contexts if context.side == "sell"), None)
            if long is None or short is None:
                raise ValueError(f"{row.intent_id}: funding execution is not an opposing hedge")
            existing = await self._store.get_open_hedged_positions()
            if any(item["intent_open"] == row.intent_id for item in existing):
                return True
            actual_pair = CrossVenuePair(
                pair.base, long[1].venue, short[1].venue, long[1].instrument, short[1].instrument
            )
            await self.record_open(
                actual_pair,
                max(context.planned_notional_usd for _, context in contexts),
                row.intent_id,
                long[0].leg_id,
                short[0].leg_id,
            )
            return True
        raise ValueError(f"{task_id}: owned exposure lacks a completed opening; explicit recovery required")

    async def record_close(self, position_id: str, intent_close_id: str) -> None:
        """Mark a position as closed."""
        await self._store.close_hedged_position(position_id, intent_close_id)

    async def get_open_positions(self) -> list[HedgedPosition]:
        """Return all currently open hedged positions."""
        from src.coordinator.leg_context import deserialize_leg_context

        rows = await self._store.get_open_hedged_positions()
        positions: list[HedgedPosition] = []
        for r in rows:
            closing = await self._store.get_intent(f"{r['position_id']}:close")
            if closing is not None and closing.status == "ALL_FILLED":
                await self.record_close(r["position_id"], closing.intent_id)
                continue
            legs = [await self._store.get_leg(r[key]) for key in ("leg_long_id", "leg_short_id")]
            if any(leg is None or not leg.execution_context_json for leg in legs):
                raise ValueError(
                    f"{r['position_id']}: opening execution context is missing; explicit recovery required"
                )
            contexts = [deserialize_leg_context(leg.execution_context_json) for leg in legs]
            if [leg.side for leg in contexts] != ["buy", "sell"]:
                raise ValueError(f"{r['position_id']}: saved long/short execution legs do not match")
            pair = CrossVenuePair(
                base=r["base"],
                venue_a=contexts[0].venue,
                venue_b=contexts[1].venue,
                instrument_a=contexts[0].instrument,
                instrument_b=contexts[1].instrument,
            )
            positions.append(
                HedgedPosition(
                    position_id=r["position_id"],
                    pair=pair,
                    intent_open=r["intent_open"],
                    leg_long_id=r["leg_long_id"],
                    leg_short_id=r["leg_short_id"],
                    notional_per_leg=r["notional_usd"],
                    opened_at=datetime.fromisoformat(r["opened_at"]).replace(tzinfo=timezone.utc).timestamp(),
                    rate_at_open_a=r.get("rate_at_open_a"),
                    rate_at_open_b=r.get("rate_at_open_b"),
                    status=r.get("status", "OPEN"),
                    intent_close=r.get("intent_close"),
                )
            )
        return positions
