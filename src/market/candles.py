"""Shared OHLCV ingestion + read for the price-watch daemon and the backtester.

Both the live watcher and the backtest replay the *same* persisted candle set
(``market_candles``, keyed by complete instrument identity). :class:`CandleService` is the single place that resolves a
watchlist item to a venue (Hyperliquid -> Binance), decides how much history to
fetch (incremental gap-fill), upserts into the store, and reads the window back.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import ccxt

from src.market.instrument import Instrument
from src.market.mtf import aggregate_candles, interval_ms, iso, iso_ms
from src.persistence.candles import CandleKey

if TYPE_CHECKING:
    from src.market.watchlist import WatchItem

logger = logging.getLogger(__name__)

DEFAULT_VENUES = ["hyperliquid", "binance"]

# Transient fetch errors worth retrying with backoff (HTTP 429 / 5xx / network timeout).
_RETRYABLE = (ccxt.RateLimitExceeded, ccxt.DDoSProtection, ccxt.ExchangeNotAvailable, ccxt.RequestTimeout)

# A front-of-window hole up to this size is treated as covered. Hyperliquid serves
# only ~18 days of 5m history and ignores ``since``, so a refetch can't extend the
# window anyway — we avoid re-downloading the whole window for a sub-day hole.
_FETCH_TOLERANCE_MS = 86400_000


@dataclass
class FillResult:
    """Outcome of one :meth:`CandleService.ensure_filled` call for one watchlist item.

    ``resolvable=False`` means no configured venue holds the symbol — a permanent
    condition the caller may cache as unresolvable. A ``None`` return from
    ``ensure_filled`` means the symbol resolved but fetching failed / returned
    nothing — a transient condition the caller may retry next cycle.
    """

    venue: str
    rows: list[dict]
    resolvable: bool = True
    instrument: Instrument | None = None


class CandleService:
    """Resolve venue, gap-fill candles into the store, read the requested window."""

    def __init__(self, exchanges: dict, registry, store, timeframe: str = "5m") -> None:
        interval_ms(timeframe)
        self._exchanges = exchanges
        self._registry = registry
        self._store = store
        self._timeframe = timeframe

    @property
    def timeframe(self) -> str:
        """Base series interval used by callers to decide when a bar has closed."""
        return self._timeframe

    async def ensure_filled(
        self,
        item: WatchItem,
        *,
        since_days: int,
        seed_days: int | None = None,
        timeframe: str | None = None,
    ) -> FillResult | None:
        """Return :class:`FillResult` covering at least ``since_days`` back.

        Resolves the instrument venue in Hyperliquid -> Binance order (falling
        through on a fetch failure so an asset unreachable on one venue is read
        from the next), fetches only the missing tail, upserts every candle, then
        reads the requested window back from the store.

        ``seed_days`` is a one-time history horizon used only on first contact —
        if the store has never held a candle for this asset/venue we reach back
        that far so the accumulated series grows as deep as the exchange serves
        (Hyperliquid clamps its 5m window; Binance paginates to the full horizon).
        Once a candle exists we fall back to ``since_days`` and just top up the
        tail, so a restart never re-downloads the whole deep history.

        ``timeframe`` overrides the service's default interval. Each interval is its
        own clean series (never mixed): it is passed to the store reads/writes as the
        row's ``interval``, so 5m / 1h / 4h / 1d never collide.
        """
        resolved = False
        for venue in [item.venue] if getattr(item, "venue", None) else DEFAULT_VENUES:
            if venue not in self._exchanges:
                continue
            inst = self._registry.find_one(
                base=item.symbol,
                venue=venue,
                market_type=item.market_type,
                quote_preference=item.quote_preference,
            )
            if inst is None:
                continue
            resolved = True
            result = await self.ensure_instrument(inst, since_days=since_days, seed_days=seed_days, timeframe=timeframe)
            if result is not None:
                return result
        return None if resolved else FillResult(venue="", rows=[], resolvable=False)

    async def ensure_instrument(
        self,
        instrument: Instrument,
        *,
        since_days: int,
        seed_days: int | None = None,
        timeframe: str | None = None,
    ) -> FillResult | None:
        """Refresh one exact market; never fall back to another trading instrument."""
        tf = timeframe or self._timeframe
        step_ms = interval_ms(tf)
        if since_days <= 0 or (seed_days is not None and seed_days <= 0):
            raise ValueError("Candle history horizons must be positive")
        key = self.candle_key(instrument, tf)
        exchange = self._exchanges[instrument.venue]
        network = getattr(exchange, "network_type", instrument.network)
        if network != instrument.network:
            raise ValueError(f"Candle network mismatch: {instrument.instrument_key}")
        latest = await self._store.candle_edge(key)
        effective_days = seed_days if seed_days and latest is None else since_days
        now_ms = int(self._now_ms())
        cutoff = now_ms - effective_days * 86400_000
        since = await self._fetch_since_ms(key, cutoff, effective_days, latest=latest)
        try:
            candles = await self._fetch_ohlcv(
                exchange,
                instrument.venue,
                instrument.venue_symbol,
                tf,
                since,
                max(1, (now_ms - since) // step_ms + 1),
            )
        except Exception as exc:
            logger.warning("fetch_ohlcv failed for %s: %s", instrument.instrument_key, exc)
            return None
        if not candles:
            logger.warning("No candles returned for %s", instrument.instrument_key)
            return None
        await self._store.save_candles(
            key,
            [
                {
                    "ts": self._iso(c[0]),
                    "open": c[1],
                    "high": c[2],
                    "low": c[3],
                    "close": c[4],
                    "volume": c[5] if len(c) > 5 else 0.0,
                }
                for c in candles
            ],
        )
        rows = await self._store.read_candles(key, self._iso(now_ms - since_days * 86400_000))
        return FillResult(venue=instrument.venue, rows=rows, instrument=instrument)

    @staticmethod
    def candle_key(instrument: Instrument, interval: str, source_interval: str = "") -> CandleKey:
        return CandleKey(
            instrument.network.value,
            instrument.venue,
            instrument.market_type,
            instrument.venue_symbol,
            interval,
            source_interval,
        )

    async def ensure_derived(
        self, instrument: Instrument, interval: str, *, since_days: int | None = None
    ) -> list[dict]:
        """Rebuild complete coarse bars from the current source window.

        Reusing previously derived tails misses corrections to earlier source bars.
        Bounded source windows keep this fresh derivation small and independent of
        concurrent cache readers. Older persisted derivatives are never decision inputs.
        """
        key = self.candle_key(instrument, interval, self._timeframe)
        since = iso(int(self._now_ms()) - since_days * 86400_000) if since_days is not None else iso(0)
        base = await self._store.read_candles(self.candle_key(instrument, self._timeframe), since)
        now_ms = int(self._now_ms())
        base = [row for row in base if iso_ms(row["ts"]) + interval_ms(self._timeframe) <= now_ms]
        derived = aggregate_candles(base, interval, source_interval=self._timeframe)
        await self._store.save_candles(key, derived)
        return derived

    async def _fetch_ohlcv(
        self, exchange, venue: str, symbol: str, timeframe: str, since_ms: int, window_candles: int
    ) -> list:
        """Fetch candles for one venue.

        Binance caps a single klines response at 1000 and ccxt's ``paginate`` mode is
        itself bounded at ~10000, so we page Binance forward in 1000-candle chunks to
        reach the full requested window (up to the seed horizon). Every other venue —
        Hyperliquid clamps its retrievable window and ignores ``since`` beyond it — is
        taken in a single call, since paging it would just spin on the same clamp.
        """
        if venue == "binance":
            return await self._fetch_paged(exchange, symbol, timeframe, since_ms, window_candles)
        return await self._fetch_with_retry(exchange, symbol, timeframe, since_ms, window_candles)

    async def _fetch_paged(self, exchange, symbol: str, timeframe: str, since_ms: int, window_candles: int) -> list:
        """Forward-page a venue that honors ``since`` into ``window_candles`` (or ``now``).

        Each request takes at most 1000 candles (a venue's per-request cap); ``since``
        advances past the last candle returned so consecutive pages are contiguous. Stops
        when the window is full, we reach the present bar, or the venue returns nothing
        (the symbol's listing or an illiquid gap).
        """
        page = 1000
        step_ms = interval_ms(timeframe)
        rows: list = []
        since = int(since_ms)
        while len(rows) < window_candles:
            chunk = await self._fetch_with_retry(exchange, symbol, timeframe, since, page)
            if not chunk:
                break
            last = chunk[-1][0]
            if last < since:
                raise ValueError(f"OHLCV page did not advance: {symbol} {timeframe} since={since}")
            rows.extend(chunk)
            if last >= int(self._now_ms()) - step_ms:
                break  # reached the present bar
            since = int(last) + step_ms
        return rows

    @staticmethod
    async def _fetch_with_retry(
        exchange, symbol: str, timeframe: str, since: int, limit: int, max_retries: int = 4
    ) -> list:
        """One ``fetch_ohlcv`` call, retrying transient rate-limit/network errors.

        A single page hitting a 429/5xx/timeout used to abort the whole symbol's backfill
        (and the live window only tops up, never deepens), so a rate-limited symbol stayed
        shallow until the next restart. On a retryable error we sleep the exchange's
        ``Retry-After`` when present, else an exponential backoff (1s→2s→4s, capped 30s),
        up to ``max_retries``; after that the error is re-raised for the caller to handle.
        """
        delay = 1.0
        last_err: Exception | None = None
        for attempt in range(max_retries + 1):
            try:
                return await exchange.fetch_ohlcv(symbol, timeframe=timeframe, since=since, limit=limit, params={})
            except _RETRYABLE as exc:
                last_err = exc
                if attempt == max_retries:
                    raise
                retry_after = getattr(exc, "retry_after", None)
                wait = float(retry_after) if retry_after else delay
                logger.warning(
                    "fetch_ohlcv rate-limited for %s %s, retrying in %.1fs (attempt %d/%d)",
                    symbol,
                    timeframe,
                    wait,
                    attempt + 1,
                    max_retries + 1,
                )
                await asyncio.sleep(wait)
                delay = min(delay * 2, 30.0)
        raise last_err  # type: ignore[misc]

    async def _fetch_since_ms(
        self,
        key: CandleKey,
        cutoff_ms: int,
        since_days: int,
        latest: dict | None = None,
    ) -> int:
        if latest is None:
            latest = await self._store.candle_edge(key)
        if latest is None:
            return int(cutoff_ms)
        earliest = await self._store.candle_edge(key, latest=False)
        earliest_ms = self._bar_ts_ms(earliest)
        latest_ms = self._bar_ts_ms(latest)
        if latest_ms <= cutoff_ms or earliest_ms <= cutoff_ms:
            return int(latest_ms)
        if latest_ms - earliest_ms < since_days * 86400_000 - _FETCH_TOLERANCE_MS:
            return int(cutoff_ms)
        return int(latest_ms)

    # ── helpers ────────────────────────────────────────────────

    @staticmethod
    def _now_ms() -> float:
        return datetime.now(timezone.utc).timestamp() * 1000

    @staticmethod
    def _iso(ms: float) -> str:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()

    @staticmethod
    def _bar_ts_ms(row: dict) -> int:
        raw = row.get("ts")
        if isinstance(raw, (int, float)):
            return int(raw)
        return int(datetime.fromisoformat(str(raw)).timestamp() * 1000)
