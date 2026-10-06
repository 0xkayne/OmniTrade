"""Linear perpetual matching is independent of each venue's native lot size."""

from dataclasses import replace

from src.market.asset import Asset
from src.market.instrument import Instrument, NetworkType
from src.market.pair_matcher import PairMatcher
from src.market.registry import InstrumentRegistry


def test_linear_contract_multipliers_remain_eligible_and_inverse_is_excluded():
    first = Instrument(
        "one",
        NetworkType.TESTNET,
        "perp",
        Asset("BTC"),
        Asset("USDT"),
        "BTC-USDT",
        contract_size=0.002,
        quantity_unit="contracts",
        qty_step=1,
    )
    second = replace(first, venue="two", contract_size=0.003, qty_step=2)
    registry = InstrumentRegistry()
    registry.add(first)
    registry.add(second)
    registry.add(replace(first, venue="inverse", is_inverse=True, contract_size=100))
    registry.add(replace(first, venue="other-network", network=NetworkType.MAINNET))
    pairs = PairMatcher(registry).find_pairs(["BTC"])
    assert len(pairs) == 1
    assert {pairs[0].instrument_a, pairs[0].instrument_b} == {first, second}
