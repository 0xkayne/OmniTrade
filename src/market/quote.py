import time
from dataclasses import dataclass, field
from decimal import Decimal
from math import isfinite
from typing import Literal

from .instrument import Instrument


@dataclass
class EstimatedFill:
    avg_price: float
    slippage_pct: float  # vs mid_price, e.g. 0.08 meaning 0.08%
    depth_consumed_levels: int
    filled_fully: bool = True  # False if book too shallow
    filled_qty_native: float = 0.0
    filled_qty_base: float = 0.0
    filled_notional_quote: float = 0.0


@dataclass
class Quote:
    instrument: Instrument
    fetched_at: float  # time.time() unix timestamp
    bid_price: float
    bid_size: float
    ask_price: float
    ask_size: float
    mid_price: float
    taker_fee_rate: float
    maker_fee_rate: float
    funding_rate: float | None = None
    next_funding_time: float | None = None
    open_interest: float | None = None
    quote_volume_24h: float | None = None
    source: str = "rest"
    exchange_at: float | None = None
    sequence_id: str | None = None

    _bids: list[tuple[float, float]] = field(default_factory=list, repr=False)
    _asks: list[tuple[float, float]] = field(default_factory=list, repr=False)

    @property
    def age_ms(self) -> float:
        return max(0.0, (time.time() - min(self.fetched_at, self.exchange_at or self.fetched_at)) * 1000)

    @property
    def spread_pct(self) -> float:
        return (self.ask_price - self.bid_price) / self.mid_price * 100

    def validate(self, max_age_ms: float, max_spread_pct: float | None = None) -> None:
        """Reject stale, crossed, malformed or unsorted books before estimating fills."""
        context = f"{self.instrument.venue}:{self.instrument.venue_symbol}"
        if not isfinite(self.fetched_at) or (self.exchange_at is not None and not isfinite(self.exchange_at)):
            raise ValueError(f"{context}: invalid quote timestamp")
        if any(
            not isfinite(value)
            for value in (self.bid_price, self.ask_price, self.bid_size, self.ask_size, self.mid_price)
        ):
            raise ValueError(f"{context}: invalid top-of-book value")
        if self.age_ms > max_age_ms or self.fetched_at > time.time() + 1 or (self.exchange_at or 0) > time.time() + 1:
            raise ValueError(f"{context}: stale quote ({self.age_ms:.1f}ms)")
        for side, descending in ((self._bids, True), (self._asks, False)):
            if not side or any(not isfinite(p) or not isfinite(q) or p <= 0 or q <= 0 for p, q in side):
                raise ValueError(f"{context}: invalid orderbook depth")
            if side != sorted(side, key=lambda level: level[0], reverse=descending):
                raise ValueError(f"{context}: unsorted orderbook")
        if not 0 < self.bid_price < self.ask_price or self.mid_price <= 0:
            raise ValueError(f"{context}: crossed or empty orderbook")
        if max_spread_pct is not None and self.spread_pct > max_spread_pct:
            raise ValueError(f"{context}: spread {self.spread_pct:.4f}% exceeds {max_spread_pct}%")

    def estimate_fill(
        self,
        amount_native: float | None = None,
        side: Literal["buy", "sell"] = "buy",
        *,
        limit_price: float | None = None,
        amount_base: float | None = None,
    ) -> EstimatedFill:
        """
        Walk native-quantity depth and value fills at each executed level.

        For BUY: walk _asks (ascending price — lowest ask first).
        For SELL: walk _bids (descending price — highest bid first).

        Returns an EstimatedFill with avg_price, slippage_pct (vs mid_price),
        depth_consumed_levels, and filled_fully flag.
        """
        if amount_base is not None:
            if amount_native is not None or self.instrument.quantity_unit != "base":
                raise ValueError(f"{self.instrument.venue_symbol}: use native quantity for contract depth")
            amount_native = amount_base
        if amount_native is None or not isfinite(amount_native) or amount_native < 0:
            raise ValueError(f"{self.instrument.venue_symbol}: invalid fill quantity")
        if side not in {"buy", "sell"}:
            raise ValueError(f"{self.instrument.venue_symbol}: invalid fill side")
        if limit_price is not None and (not isfinite(limit_price) or limit_price <= 0):
            raise ValueError(f"{self.instrument.venue_symbol}: invalid fill limit")
        if amount_native == 0.0:
            return EstimatedFill(avg_price=0.0, slippage_pct=0.0, depth_consumed_levels=0, filled_fully=True)

        orderbook = self._asks if side == "buy" else self._bids

        if not orderbook:
            return EstimatedFill(avg_price=0.0, slippage_pct=0.0, depth_consumed_levels=0, filled_fully=False)

        remaining = Decimal(str(amount_native))
        total_quote = Decimal(0)
        total_base = Decimal(0)
        filled_qty = Decimal(0)
        contract_size = Decimal(str(self.instrument.contract_size))
        levels_consumed = 0

        for price, qty in orderbook:
            if limit_price is not None and (
                (side == "buy" and price > limit_price) or (side == "sell" and price < limit_price)
            ):
                break
            take = min(Decimal(str(qty)), remaining)
            px = Decimal(str(price))
            base = take * contract_size if self.instrument.quantity_unit == "contracts" else take
            quote = base if self.instrument.is_inverse else base * px
            base = base / px if self.instrument.is_inverse else base
            total_quote += quote
            total_base += base
            filled_qty += take
            remaining -= take
            levels_consumed += 1
            if remaining <= 0:
                break

        if filled_qty == 0:
            return EstimatedFill(avg_price=0.0, slippage_pct=0.0, depth_consumed_levels=0, filled_fully=False)

        avg_price = float(total_quote / total_base)
        filled_fully = remaining == 0

        if self.mid_price > 0:
            if side == "buy":
                slippage_pct = ((avg_price - self.mid_price) / self.mid_price) * 100
            else:
                slippage_pct = ((self.mid_price - avg_price) / self.mid_price) * 100
        else:
            slippage_pct = 0.0

        return EstimatedFill(
            avg_price=avg_price,
            slippage_pct=slippage_pct,
            depth_consumed_levels=levels_consumed,
            filled_fully=filled_fully,
            filled_qty_native=float(filled_qty),
            filled_qty_base=float(total_base),
            filled_notional_quote=float(total_quote),
        )
