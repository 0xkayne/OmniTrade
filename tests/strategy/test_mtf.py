"""Tests for MTF helpers: fine->coarse aggregation, hybrid merge, point-in-time trend."""

import pytest

from src.market.mtf import (
    aggregate_candles,
    bar_contexts,
    coarse_trend,
    interval_ms,
    iso,
    merge_coarse,
)
from src.strategy.mtf import make_buy_prefilter

M = 60_000
H = 3_600_000
D = 86_400_000


def _row(ts, o, h, lo, c, v=1):
    return {"ts": ts, "open": o, "high": h, "low": lo, "close": c, "volume": v}


def test_interval_ms():
    assert interval_ms("5m") == 5 * M
    assert interval_ms("1h") == H
    assert interval_ms("1d") == D
    assert interval_ms("1w") == 7 * D


def test_aggregate_six_5m_to_1h():
    epoch = H * 10  # 10:00 UTC
    rows = [
        _row(iso(epoch), 100, 101, 99, 100),
        _row(iso(epoch + 5 * M), 100, 103, 100, 102, 2),
        _row(iso(epoch + 10 * M), 102, 102, 98, 98),
        _row(iso(epoch + 15 * M), 98, 99, 97, 99),
        _row(iso(epoch + 20 * M), 99, 105, 99, 104, 3),
        _row(iso(epoch + 25 * M), 104, 104, 100, 101),
    ]
    out = aggregate_candles(rows, "1h")
    assert len(out) == 1
    b = out[0]
    assert (b["open"], b["high"], b["low"], b["close"], b["volume"]) == (100, 105, 97, 101, 9)


def test_merge_coarse_prefers_derived_over_store():
    # a coarse daily bar already aggregated for day 10 (high 110) overrides the store's day-10 bar.
    derived = [_row(iso(10 * D), 100, 110, 90, 105)]
    store1d = [
        _row(iso(9 * D), 95, 96, 94, 95),
        _row(iso(10 * D), 99, 100, 98, 99),
    ]
    out = merge_coarse(derived, store1d)
    assert len(out) == 2
    assert out[0]["ts"] == iso(9 * D)
    assert out[1]["ts"] == iso(10 * D)
    assert out[1]["high"] == 110  # derived won (store day-10 bar had high=100)


def test_coarse_trend_point_in_time():
    down = [_row(iso(i * D), c, c, c, c) for i, c in enumerate([100, 99, 98, 97])]
    # On day 4 (all 4 bars completed) -> last 97 < SMA3(99,98,97)=98 -> downtrend.
    assert coarse_trend(down, iso(4 * D + H), "1d", 3) == -1
    # On day 1 only day 0 is completed -> insufficient (needs 3) -> neutral.
    assert coarse_trend(down, iso(1 * D + H), "1d", 3) == 0
    # On day 3 the day-3 bar is forming (excluded); completed = days 0-2 close [100,99,98],
    # last 98 < (100+99+98)/3 = 99 -> downtrend.
    assert coarse_trend(down, iso(3 * D + H), "1d", 3) == -1
    # Uptrend series.
    up = [_row(iso(i * D), c, c, c, c) for i, c in enumerate([97, 98, 99, 100])]
    assert coarse_trend(up, iso(4 * D + H), "1d", 3) == 1


def test_contexts_aligned_to_base():
    derived = [_row(iso(i * D), c, c, c, c) for i, c in enumerate([100, 99, 98, 97])]
    base = [_row(iso(4 * D + H), 100, 100, 100, 100), _row(iso(4 * D + 2 * H), 100, 100, 100, 100)]
    ctx = bar_contexts(base, derived, [], "1d", 3)  # derived = 5m-covered coarse; store = deep history
    assert len(ctx) == len(base)  # aligned to base rows
    assert ctx[0]["coarse_trend"] == -1  # 4 completed dailies, downtrend
    # Disabled interval -> empty contexts (gate inert).
    assert bar_contexts(base, derived, [], "", 3) == [{}, {}]


def test_flat_coarse_trend_is_neutral_and_batch_matches_point_in_time():
    coarse = [_row(iso(i * D), close, close, close, close) for i, close in enumerate([100, 100, 100, 99, 101])]
    base = [_row(iso(i * H), 100, 100, 100, 100) for i in range(6 * 24)]
    assert coarse_trend(coarse, iso(3 * D), "1d", 3) == 0
    assert [context["coarse_trend"] for context in bar_contexts(base, coarse, [], "1d", 3)] == [
        coarse_trend(coarse, row["ts"], "1d", 3) for row in base
    ]


async def test_ensure_derived_incremental(tmp_path):
    from pathlib import Path

    from src.market.asset import Asset
    from src.market.candles import CandleService
    from src.market.instrument import Instrument, NetworkType
    from src.persistence.store import PersistenceStore

    store = PersistenceStore(Path(":memory:"), tmp_path / "jsonl")
    await store.initialize()
    inst = Instrument("hyperliquid", NetworkType.TESTNET, "perp", Asset("SOL"), Asset("USDT"), "SOL/USDT:USDT")
    service = CandleService({}, None, store)
    epoch = H * 10  # 10:00 UTC
    # Only a complete set of 12 five-minute bars is a reliable hourly candle.
    for i in range(12):
        await store.save_candles(service.candle_key(inst, "5m"), [_row(iso(epoch + i * 5 * M), 100, 105, 95, 100 + i)])
    d1 = await service.ensure_derived(inst, "1h")
    assert len(d1) == 1
    assert d1[0]["close"] == 111  # last 5m close aggregates into the hourly close
    assert d1[0]["high"] == 105 and d1[0]["low"] == 95
    # Second call with no new 5m -> no duplicate (incremental, unchanged).
    d2 = await service.ensure_derived(inst, "1h")
    assert len(d2) == 1
    await store.close()


def test_partial_buckets_do_not_override_complete_exchange_history():
    fine = [_row(iso(H + i * 5 * M), 100, 110, 90, 100 + i) for i in range(6)]
    derived = aggregate_candles(fine, "1h", source_interval="5m")
    assert derived == []
    assert merge_coarse(derived, [_row(iso(H), 100, 120, 80, 120)])[0]["close"] == 120


def test_aggregation_requires_contiguous_source_and_orders_by_timestamp():
    fine = [_row(iso(H + i * 5 * M), 100 + i, 120, 80, 100 + i) for i in range(12)]
    assert aggregate_candles(fine[:5] + fine[6:], "1h", source_interval="5m") == []
    result = aggregate_candles(list(reversed(fine)), "1h", source_interval="5m")
    assert (result[0]["open"], result[0]["close"]) == (100, 111)
    with pytest.raises(ValueError, match="Duplicate"):
        aggregate_candles([*fine, fine[0]], "1h", source_interval="5m")


def test_weekly_buckets_start_on_monday():
    monday = "2026-09-28T00:00:00+00:00"
    rows = [_row(monday, 100, 110, 90, 100), _row("2026-10-04T00:00:00+00:00", 100, 120, 90, 120)]
    assert [row["ts"] for row in aggregate_candles(rows, "1w")] == [monday]
    assert coarse_trend(aggregate_candles(rows, "1w"), "2026-10-04T23:59:59+00:00", "1w", 1) == 0


@pytest.mark.parametrize("interval", ["0m", "5", "-1h", "abc"])
def test_invalid_intervals_are_rejected(interval):
    with pytest.raises(ValueError, match="interval"):
        interval_ms(interval)


async def test_derived_candles_reflect_older_source_corrections(tmp_path):
    from src.market.asset import Asset
    from src.market.candles import CandleService
    from src.market.instrument import Instrument, NetworkType
    from src.persistence.store import PersistenceStore

    store = PersistenceStore(tmp_path / "candles.sqlite", tmp_path / "audit")
    writer = PersistenceStore(tmp_path / "candles.sqlite", tmp_path / "audit")
    await store.initialize()
    await writer.initialize()
    instrument = Instrument("test", NetworkType.TESTNET, "spot", Asset("BTC"), Asset("USDT"), "BTCUSDT")
    service = CandleService({}, None, store)
    key = service.candle_key(instrument, "5m")
    try:
        rows = [_row(iso(H + i * 5 * M), 100, 100, 100, 100) for i in range(36)]
        await store.save_candles(key, rows)
        assert len(await service.ensure_derived(instrument, "1h")) == 3
        rows[11]["close"] = 120
        await writer.save_candles(key, [rows[11]])
        refreshed = await service.ensure_derived(instrument, "1h")
        assert refreshed[0]["close"] == 120
        restarted = CandleService({}, None, store)
        assert (await restarted.ensure_derived(instrument, "1h"))[0]["close"] == 120
    finally:
        await store.close()
        await writer.close()


async def test_derived_window_ignores_stale_partial_cache_and_forming_source(tmp_path, monkeypatch):
    from src.market.asset import Asset
    from src.market.candles import CandleService
    from src.market.instrument import Instrument, NetworkType
    from src.persistence.store import PersistenceStore

    store = PersistenceStore(tmp_path / "candles.sqlite", tmp_path / "audit")
    await store.initialize()
    instrument = Instrument("test", NetworkType.TESTNET, "spot", Asset("BTC"), Asset("USDT"), "BTCUSDT")
    service = CandleService({}, None, store)
    now = 33 * D
    monkeypatch.setattr(service, "_now_ms", lambda: now)
    try:
        source = [_row(iso(30 * D + i * 5 * M), 100, 100, 100, 100) for i in range(3 * 288 + 1)]
        await store.save_candles(service.candle_key(instrument, "5m"), source)
        await store.save_candles(service.candle_key(instrument, "1h", "5m"), [_row(iso(now), 999, 999, 999, 999)])
        derived = await service.ensure_derived(instrument, "1h", since_days=1)
        assert len(derived) == 24
        assert derived[0]["ts"] == iso(32 * D)
        assert derived[-1]["ts"] == iso(now - H)
        assert all(row["close"] == 100 for row in derived)
    finally:
        await store.close()


def test_make_buy_prefilter():
    from src.strategy.base import Bar

    assert make_buy_prefilter("", 10) is None  # disabled
    pref = make_buy_prefilter("1d", 10)
    assert pref(Bar(ts="t", open=1, high=1, low=1, close=1, context={"coarse_trend": -1})) is False
    assert pref(Bar(ts="t", open=1, high=1, low=1, close=1, context={"coarse_trend": 1})) is True
    assert pref(Bar(ts="t", open=1, high=1, low=1, close=1)) is True  # missing context -> allow
