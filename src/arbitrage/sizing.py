"""Match linear hedge quantities without exceeding either leg's budget."""

from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal
from math import lcm

from src.market.instrument import Instrument


@dataclass(frozen=True)
class ArbQuantity:
    qty_base: float
    qty_native_a: float
    qty_native_b: float


def match_arb_quantity(
    instrument_a: Instrument,
    instrument_b: Instrument,
    price_a: float,
    price_b: float,
    notional_per_leg: float,
) -> ArbQuantity:
    """Choose the largest common base quantity on both native quantity grids."""
    instruments = (instrument_a, instrument_b)
    prices = (Decimal(str(price_a)), Decimal(str(price_b)))
    budget = Decimal(str(notional_per_leg))
    if any(not value.is_finite() or value <= 0 for value in (*prices, budget)):
        raise ValueError("arbitrage prices and per-leg budget must be positive and finite")
    if instrument_a.base != instrument_b.base or instrument_a.network != instrument_b.network:
        raise ValueError("arbitrage requires matching base assets and networks")
    if instrument_a.venue == instrument_b.venue:
        raise ValueError("arbitrage requires different venues")
    multipliers = []
    steps = []
    for instrument in instruments:
        if instrument.market_type != "perp" or instrument.is_inverse:
            raise ValueError(f"{instrument.venue}: automated arbitrage supports linear perpetuals only")
        multiplier = Decimal(str(instrument.contract_size if instrument.quantity_unit == "contracts" else 1))
        step = Decimal(str(instrument.qty_step))
        if not step.is_finite() or step < 0:
            raise ValueError(f"{instrument.venue}: invalid native quantity step")
        multipliers.append(multiplier)
        if step:
            steps.append(step * multiplier)
    quantity = min(budget / price for price in prices)
    if steps:
        scale = 10 ** max(max(0, -step.as_tuple().exponent) for step in steps)
        common_step = Decimal(lcm(*(int(step * scale) for step in steps))) / scale
        quantity = (quantity / common_step).to_integral_value(rounding=ROUND_FLOOR) * common_step
    native = [quantity / multiplier for multiplier in multipliers]
    for instrument, price, qty in zip(instruments, prices, native, strict=True):
        if (
            qty <= 0
            or qty < Decimal(str(instrument.min_qty))
            or quantity * price < Decimal(str(instrument.min_notional))
        ):
            raise ValueError(f"{instrument.venue}: common hedge quantity is below the trading minimum")
    return ArbQuantity(float(quantity), float(native[0]), float(native[1]))
