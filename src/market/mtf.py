"""Multi-timeframe (MTF) helpers shared by the backtest engine and the live watcher.

Coarse bars are DERIVED from the base series (exact OHLCV aggregation) so any MTF
context is consistent with the base signal; where the base doesn't cover (deep
history), the independently-fetched store coarse bars are used as-is. The two are
merged into a single time-ordered series, with derived bars winning on overlap.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from datetime import datetime, timezone

_INTERVALS = {"m": 60_000, "h": 3_600_000, "d": 86_400_000, "w": 604_800_000}


def interval_ms(timeframe: str) -> int:
    """Milliseconds per bar for an interval like ``5m``/``1h``/``1d``."""
    m = re.fullmatch(r"([1-9][0-9]*)([mhdw])", timeframe)
    if not m:
        raise ValueError(f"Invalid candle interval: {timeframe!r}")
    return int(m.group(1)) * _INTERVALS[m.group(2)]


def iso_ms(ts: str) -> int:
    return int(datetime.fromisoformat(ts).timestamp() * 1000)


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def _bucket_start(timestamp_ms: int, interval: str) -> int:
    step = interval_ms(interval)
    # Venue weekly candles start on Monday, while the Unix epoch is Thursday.
    origin = 4 * _INTERVALS["d"] if interval.endswith("w") else 0
    return ((timestamp_ms - origin) // step) * step + origin


def aggregate_candles(rows: list[dict], interval: str, *, source_interval: str | None = None) -> list[dict]:
    """Bucket fine bars into ``interval`` and aggregate OHLCV exactly (UTC).

    open = first fine open, high = max, low = min, close = last fine close, volume = sum.
    With an explicit source interval, only complete contiguous buckets are returned.
    Partial boundary buckets must not replace a complete independent coarse candle.
    """
    step = interval_ms(interval)
    source_step = interval_ms(source_interval) if source_interval else None
    if source_step and (source_step > step or step % source_step):
        raise ValueError(f"Cannot aggregate {source_interval} candles into {interval}")
    buckets: dict[int, dict] = {}
    timestamps: dict[int, set[int]] = {}
    for r in sorted(rows, key=lambda row: iso_ms(row["ts"])):
        ts_ms = iso_ms(r["ts"])
        bucket = _bucket_start(ts_ms, interval)
        seen = timestamps.setdefault(bucket, set())
        if ts_ms in seen:
            raise ValueError(f"Duplicate source candle at {r['ts']}")
        seen.add(ts_ms)
        o = float(r.get("open") or r.get("close") or 0.0)
        h = float(r.get("high") or o)
        lo = float(r.get("low") or o)
        c = float(r.get("close") or o)
        v = float(r.get("volume") or r.get("vol") or 0.0)
        b = buckets.get(bucket)
        if b is None:
            buckets[bucket] = {"ts": iso(bucket), "open": o, "high": h, "low": lo, "close": c, "volume": v}
        else:
            b["high"] = max(b["high"], h)
            b["low"] = min(b["low"], lo)
            b["close"] = c
            b["volume"] += v
    return [
        buckets[k]
        for k in sorted(buckets)
        if source_step is None or timestamps[k] == set(range(k, k + step, source_step))
    ]


def merge_coarse(derived: list[dict], store_coarse: list[dict]) -> list[dict]:
    """Merge two already-coarse series by bucket ts, preferring the derived (consistent) bars."""
    merged: dict[int, dict] = {}
    for r in store_coarse:
        merged[iso_ms(r["ts"])] = r
    for r in derived:
        merged[iso_ms(r["ts"])] = r
    return [merged[k] for k in sorted(merged)]


def coarse_trend(coarse_rows: list[dict], ts: str, interval: str, sma_n: int) -> int:
    """Point-in-time trend of the last COMPLETED coarse bar vs its SMA_N at ``ts``.

    A coarse bar completes at the end of its bucket; at time ``ts`` the bar for the
    bucket containing ``ts`` is still forming, so we use only buckets strictly before
    it. Returns +1 (last completed close > its SMA_N, uptrend), -1 (downtrend), or
    0 (flat or insufficient completed history -> neutral).
    """
    if sma_n <= 0:
        raise ValueError("Coarse trend SMA length must be positive")
    ts_ms = iso_ms(ts)
    ts_bucket = _bucket_start(ts_ms, interval)
    completed = [r for r in coarse_rows if iso_ms(r["ts"]) < ts_bucket]
    if len(completed) < sma_n:
        return 0
    closes = [float(r["close"]) for r in completed[-sma_n:]]
    mean = sum(closes) / sma_n
    return (closes[-1] > mean) - (closes[-1] < mean)


def bar_contexts(
    base_rows: list[dict], derived_coarse: list[dict], store_coarse: list[dict], interval: str, sma_n: int
) -> list[dict]:
    """Per-base-bar MTF context dicts (``{"coarse_trend": ...}``), aligned to ``base_rows``.

    ``derived_coarse`` is freshly aggregated from the complete base series (covers the base
    window); ``store_coarse`` is the independently-fetched coarse (deep history). The two are
    merged (derived wins) before the point-in-time trend is computed. Returns empty contexts
    when ``interval`` is disabled.
    """
    if not interval:
        return [{} for _ in base_rows]
    if sma_n <= 0:
        raise ValueError("Coarse trend SMA length must be positive")
    hybrid = merge_coarse(derived_coarse, store_coarse)
    timestamps = [iso_ms(row["ts"]) for row in hybrid]
    trends = []
    closes = [float(row["close"]) for row in hybrid]
    for index, close in enumerate(closes):
        if index + 1 < sma_n:
            trends.append(0)
        else:
            mean = sum(closes[index + 1 - sma_n : index + 1]) / sma_n
            trends.append((close > mean) - (close < mean))
    contexts = []
    for row in base_rows:
        completed = bisect_left(timestamps, _bucket_start(iso_ms(row["ts"]), interval))
        contexts.append({"coarse_trend": trends[completed - 1] if completed else 0})
    return contexts
