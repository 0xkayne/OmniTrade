from dataclasses import replace

import pytest

from src.arbitrage.sizing import match_arb_quantity
from tests.coordinator.conftest import make_btc_usdt_perp


def test_common_base_grid_respects_both_budgets_and_native_contract_units():
    a = replace(make_btc_usdt_perp("binance"), qty_step=0.003, min_qty=0)
    b = replace(
        make_btc_usdt_perp("hyperliquid"), qty_step=1, min_qty=0, quantity_unit="contracts", contract_size=0.002
    )
    result = match_arb_quantity(a, b, 100, 110, 10)
    assert result.qty_base == pytest.approx(0.09)
    assert result.qty_native_a == pytest.approx(0.09)
    assert result.qty_native_b == 45
    assert a.quote_notional(result.qty_native_a, 100) <= 10
    assert b.quote_notional(result.qty_native_b, 110) <= 10


def test_common_quantity_below_either_minimum_is_rejected():
    a = make_btc_usdt_perp("binance")
    b = replace(make_btc_usdt_perp("hyperliquid"), min_notional=12)
    with pytest.raises(ValueError, match="minimum"):
        match_arb_quantity(a, b, 100, 110, 10)


def test_inverse_contract_is_not_automatically_tradable():
    a = make_btc_usdt_perp("binance")
    b = replace(make_btc_usdt_perp("hyperliquid"), is_inverse=True, quantity_unit="contracts")
    with pytest.raises(ValueError, match="linear perpetuals only"):
        match_arb_quantity(a, b, 100, 110, 10)
