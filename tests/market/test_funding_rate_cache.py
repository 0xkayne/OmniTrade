"""Malformed funding observations remain unknown and never become trade inputs."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.market.asset import Asset
from src.market.funding_rate_cache import FundingRateCache
from src.market.instrument import Instrument, NetworkType


async def test_funding_rates_normalize_valid_values_and_reject_nonfinite_payloads(caplog):
    first = Instrument("test", NetworkType.TESTNET, "perp", Asset("BTC"), Asset("USDT"), "BTCUSDT")
    instruments = [first, replace(first, venue_symbol="ETHUSDT"), replace(first, venue_symbol="SOLUSDT")]
    exchange = SimpleNamespace(
        network_type=NetworkType.TESTNET,
        fetch_funding_rates=AsyncMock(
            return_value={
                "BTCUSDT": {"fundingRate": "0.001"},
                "ETHUSDT": {"fundingRate": float("nan"), "nextFundingTimestamp": float("inf")},
                "SOLUSDT": "malformed",
            }
        ),
    )
    cache = FundingRateCache({"test": exchange})
    await cache.refresh(instruments)
    assert cache.get("test", "BTCUSDT")["funding_rate"] == 0.001
    assert cache.get("test", "ETHUSDT") == {"funding_rate": None, "next_funding_time": None}
    assert cache.get("test", "SOLUSDT") is None
    assert "Invalid funding rate for test:ETHUSDT" in caplog.text
    assert "Malformed funding rate payload for test:SOLUSDT" in caplog.text
    with pytest.raises(ValueError, match="network mismatch"):
        await cache.refresh([replace(first, network=NetworkType.MAINNET)])
