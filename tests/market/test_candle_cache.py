"""Qualified candle caches cannot mix products, networks or derived sources."""

from dataclasses import replace
from pathlib import Path

import pytest

from src.persistence.candles import CandleKey
from src.persistence.store import PersistenceStore

TS = "2026-10-01T00:00:00+00:00"


async def test_all_identity_dimensions_separate_cache_rows(tmp_path):
    store = PersistenceStore(Path(":memory:"), tmp_path / "audit")
    await store.initialize()
    try:
        base = CandleKey("testnet", "binance", "spot", "BTCUSDT", "5m")
        keys = [
            base,
            replace(base, network="mainnet"),
            replace(base, venue="hyperliquid"),
            replace(base, market_type="perp"),
            replace(base, venue_symbol="BTCUSDC"),
            replace(base, interval="1h"),
            replace(base, interval="1h", source_interval="5m"),
            replace(base, interval="1h", source_interval="15m"),
        ]
        for value, key in enumerate(keys):
            await store.save_candles(key, [{"ts": TS, "close": value}])
        for value, key in enumerate(keys):
            assert (await store.read_candles(key))[0]["close"] == value
    finally:
        await store.close()


async def test_legacy_rows_require_explicit_import_and_remain_intact(tmp_path):
    store = PersistenceStore(Path(":memory:"), tmp_path / "audit")
    await store.initialize()
    try:
        await store.upsert_watch_candle("BTC", "binance", TS, 100, 110, 90, 101)
        key = CandleKey("mainnet", "binance", "spot", "BTCUSDT", "5m")
        assert await store.read_candles(key) == []
        assert await store.import_legacy_candles(key, asset="BTC") == 1
        assert (await store.read_candles(key))[0]["close"] == 101
        assert len(await store.get_watch_candles("BTC", "binance", "1970-01-01")) == 1
        assert await store.read_candles(replace(key, market_type="perp")) == []
        await store.save_candles(key, [{"ts": TS, "close": 102}])
        assert await store.import_legacy_candles(key, asset="BTC") == 0
        assert (await store.read_candles(key))[0]["close"] == 102
    finally:
        await store.close()


async def test_derived_import_requires_declared_source_interval(tmp_path):
    store = PersistenceStore(Path(":memory:"), tmp_path / "audit")
    await store.initialize()
    try:
        key = CandleKey("mainnet", "binance", "spot", "BTCUSDT", "1h")
        with pytest.raises(ValueError, match="source interval"):
            await store.import_legacy_candles(key, asset="BTC", derived=True)
        await store.upsert_derived_candles([("BTC", "binance", "1h", TS, 100, 110, 90, 101, 1)])
        source = replace(key, source_interval="5m")
        assert await store.import_legacy_candles(source, asset="BTC", derived=True) == 1
        assert await store.read_candles(replace(source, source_interval="15m")) == []
    finally:
        await store.close()
