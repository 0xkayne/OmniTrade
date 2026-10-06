"""Tests for WebSocket orderbook cache behavior."""

import pytest

from src.exchange.orderbook_cache import OrderbookCache
from src.market.asset import Asset
from src.market.instrument import Instrument, NetworkType

BTC = Asset("BTC")
USDT = Asset("USDT")


def make_instrument(venue: str) -> Instrument:
    return Instrument(
        venue=venue,
        network=NetworkType.TESTNET,
        market_type="spot",
        base=BTC,
        quote=USDT,
        venue_symbol="BTC/USDT",
    )


def make_cache() -> OrderbookCache:
    cache = OrderbookCache.__new__(OrderbookCache)
    cache._networks = {"binance": "testnet", "okx": "testnet"}
    cache._max_staleness_ms = 500
    cache._max_silence_sec = 5.0
    cache._ws_exchanges = {}
    cache._cache = {}
    cache._tasks = {}
    cache._stale_keys = set()
    return cache


def test_orderbook_cache_keys_same_symbol_by_venue():
    cache = make_cache()

    cache._apply_update(
        "binance_spot",
        "BTC/USDT",
        {"symbol": "BTC/USDT", "bids": [[50000.0, 1.0]], "asks": [[50010.0, 1.0]]},
    )
    cache._apply_update(
        "okx_spot",
        "BTC/USDT",
        {"symbol": "BTC/USDT", "bids": [[60000.0, 1.0]], "asks": [[60010.0, 1.0]]},
    )

    binance_quote = cache.get_quote(make_instrument("binance"))
    okx_quote = cache.get_quote(make_instrument("okx"))

    assert binance_quote is not None
    assert okx_quote is not None
    assert binance_quote.bid_price == pytest.approx(50000.0)
    assert okx_quote.bid_price == pytest.approx(60000.0)


@pytest.mark.parametrize(
    "bad_book",
    [
        {"bids": [[float("nan"), 1]], "asks": [[101, 1]]},
        {"bids": [[100, -1]], "asks": [[101, 1]]},
        {"bids": [[100, 1]], "asks": [[101, float("inf")]]},
        {"bids": [[102, 1]], "asks": [[101, 1]]},
        {"bids": [[100, 1], [101, 1]], "asks": [[102, 1]]},
        {"bids": [], "asks": [[101, 1]]},
        {"bids": [[100]], "asks": [[101, 1]]},
        {"symbol": "ETH/USDT", "bids": [[100, 1]], "asks": [[101, 1]]},
    ],
)
def test_invalid_snapshot_invalidates_previous_fresh_quote(bad_book):
    cache = make_cache()
    cache._apply_update("binance_spot", "BTC/USDT", {"bids": [[100, 1]], "asks": [[101, 1]]})
    assert cache.get_quote(make_instrument("binance")) is not None
    cache._apply_update("binance_spot", "BTC/USDT", bad_book)
    assert cache.get_quote(make_instrument("binance")) is None


async def test_cache_closes_each_client_once_even_after_shutdown_error():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    cache = make_cache()
    first = SimpleNamespace(close=AsyncMock(side_effect=RuntimeError("shutdown failed")))
    second = SimpleNamespace(close=AsyncMock())
    cache._ws_exchanges = {"binance_spot": first, "binance_swap": second}
    await cache.close()
    await cache.close()
    first.close.assert_awaited_once()
    second.close.assert_awaited_once()
