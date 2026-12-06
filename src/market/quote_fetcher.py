"""QuoteFetcher — fetches real-time Quote snapshots for one or more Instruments."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Protocol

    from .instrument import Instrument
    from .quote import Quote

    class OrderbookCache(Protocol):
        """The minimal surface QuoteFetcher needs from the exchange-layer WS cache.

        Declared here instead of imported so that ``market`` never depends on
        ``exchange``; see docs/developer-guide/standards/directory-structure.md §3.
        """

        def get_quote(self, instrument: Instrument) -> Quote | None: ...

        async def close(self) -> None: ...


logger = logging.getLogger(__name__)


class QuoteFetcher:
    """
    Fetches real-time Quote snapshots for one or more Instruments.

    Uses WebSocket-streamed local cache when available; falls back to
    REST exchange.fetch_orderbook() on cache miss or staleness.

    For perp instruments, funding rate / next funding time are enriched
    via a dedicated REST call after the orderbook is obtained.  This
    enrichment is always best-effort — failures never block the Quote.
    """

    def __init__(self, exchanges: dict[str, object], cache: OrderbookCache | None = None):
        self._exchanges = exchanges
        self._cache = cache

    async def fetch(
        self,
        instrument: Instrument,
        depth: int = 20,
        *,
        enrich_funding: bool = True,
        enrich_statistics: bool = True,
    ) -> Quote:
        """Fetch a Quote for *instrument*.

        Tries the WebSocket cache first; falls back to a REST orderbook
        call.  For perp instruments the funding rate is enriched afterward
        (unless *enrich_funding* is False, which *fetch_many* uses so it
        can batch funding calls by venue). 24h volume / open interest (and a
        backfill of HIP-3 funding) are enriched via ``fetch_market_statistics``
        for all market types (unless *enrich_statistics* is False, which
        *fetch_many* uses so it can batch those calls by venue).
        """
        exchange = self._exchanges.get(instrument.venue)
        if exchange is None:
            raise ValueError(f"No exchange adapter for venue '{instrument.venue}'")
        if getattr(exchange, "network_type", instrument.network) != instrument.network:
            raise ValueError(f"Quote network mismatch: {instrument.instrument_key}")

        # Try WebSocket cache first
        quote: Quote | None = None
        if self._cache is not None:
            quote = self._cache.get_quote(instrument)

        if quote is None:
            # REST fallback — orderbook only (funding enriched below)
            quote = await self._fetch_rest(instrument, exchange, depth)

        # Single, unified funding enrichment for perp instruments.
        # fetch_many sets enrich_funding=False so it can batch calls.
        if enrich_funding and instrument.market_type == "perp":
            await self._enrich_funding(quote, exchange)

        # Volume/OI (and HIP-3 funding backfill) applies to both spot and perp.
        if enrich_statistics:
            await self._enrich_statistics(quote, exchange)

        return quote

    async def _fetch_rest(self, instrument: Instrument, exchange, depth: int) -> Quote:
        """Fetch a Quote via REST orderbook call.  Funding data is NOT populated
        here — it is always added by *fetch* / *fetch_many* afterward so that
        there is a single code path for enrichment.
        """
        from .quote import Quote

        ob = await exchange.fetch_orderbook(instrument.venue_symbol, depth)
        # Stamp after the book returns so venue RTT is not counted as age before
        # the snapshot exists. Batch funding/statistics enrichment in fetch_many
        # can still age quotes; execution intents that cross venues may need a
        # wider max_quote_age_ms.
        fetched_at = time.time()

        bids = _parse_orderbook_side(ob.get("bids", []))
        asks = _parse_orderbook_side(ob.get("asks", []))

        if not bids or not asks:
            logger.warning("Empty orderbook for %s on %s", instrument.venue_symbol, instrument.venue)

        bid_price = bids[0][0] if bids else 0.0
        bid_size = bids[0][1] if bids else 0.0
        ask_price = asks[0][0] if asks else 0.0
        ask_size = asks[0][1] if asks else 0.0

        if bid_price > 0 and ask_price > 0:
            mid_price = (bid_price + ask_price) / 2.0
        elif ask_price > 0:
            mid_price = ask_price
        elif bid_price > 0:
            mid_price = bid_price
        else:
            mid_price = 0.0

        exchange_at = None
        if ob.get("timestamp") is not None:
            # Adapters expose exchange timestamps in milliseconds. Values that
            # are clearly microseconds (seen on Arcus L2) are scaled down.
            raw_ts = float(ob["timestamp"])
            if raw_ts > 1e14:
                raw_ts /= 1000.0
            exchange_at = raw_ts / 1000.0

        return Quote(
            instrument=instrument,
            fetched_at=fetched_at,
            exchange_at=exchange_at,
            sequence_id=str(ob["nonce"]) if ob.get("nonce") is not None else None,
            bid_price=bid_price,
            bid_size=bid_size,
            ask_price=ask_price,
            ask_size=ask_size,
            mid_price=mid_price,
            taker_fee_rate=instrument.taker_fee_rate,
            maker_fee_rate=instrument.maker_fee_rate,
            _bids=bids,
            _asks=asks,
        )

    # ------------------------------------------------------------------
    # Funding rate helpers (best-effort — never raise)
    # ------------------------------------------------------------------

    @staticmethod
    async def _fetch_funding(exchange, instrument: Instrument) -> tuple[float | None, float | None]:
        """Fetch funding rate and next funding time for a perp instrument.

        Returns (funding_rate, next_funding_time) — both floats or None.
        Funding rate is a decimal (e.g. 0.0001 = 0.01%).
        Next funding time is a Unix timestamp in seconds.
        Failures are logged and return (None, None).
        """
        try:
            fr_data = await exchange.fetch_funding_rate(instrument.venue_symbol)
            funding_rate = fr_data.get("fundingRate")
            nft = fr_data.get("nextFundingTimestamp")
            next_funding_time: float | None = None
            if isinstance(nft, (int, float)) and nft > 0:
                next_funding_time = nft / 1000.0  # ms → seconds
            return funding_rate, next_funding_time
        except Exception:
            logger.warning(
                "Failed to fetch funding rate for %s on %s",
                instrument.venue_symbol,
                instrument.venue,
                exc_info=True,
            )
            return None, None

    @staticmethod
    def _apply_funding(quote: Quote, funding_rate: float | None, next_funding_time: float | None) -> None:
        """Set funding fields on *quote* in-place."""
        quote.funding_rate = funding_rate
        quote.next_funding_time = next_funding_time

    async def _enrich_funding(self, quote: Quote, exchange) -> None:
        """Enrich a single Quote with funding rate data (single REST call)."""
        funding_rate, next_funding_time = await self._fetch_funding(exchange, quote.instrument)
        self._apply_funding(quote, funding_rate, next_funding_time)

    # ------------------------------------------------------------------
    # Statistics helpers (24h volume / open interest / HIP-3 funding fill;
    # best-effort — never raise)
    # ------------------------------------------------------------------

    @staticmethod
    def _apply_statistics(quote: Quote, stats: dict) -> None:
        """Set volume/OI fields on *quote* in-place (coerced to float or None).

        HIP-3 perp funding is not returned by ``fetch_funding_rates`` (which
        issues ``metaAndAssetCtxs`` without a dex, i.e. native perps only), so
        when the funding enrichment left *funding_rate* as None we backfill it
        from the statistics payload.
        """
        qv = stats.get("quote_volume_24h")
        oi = stats.get("open_interest")
        quote.quote_volume_24h = float(qv) if qv is not None else None
        quote.open_interest = float(oi) if oi is not None else None
        fr = stats.get("funding_rate")
        if quote.funding_rate is None and fr is not None:
            quote.funding_rate = float(fr)
        nft = stats.get("next_funding_time")
        if quote.next_funding_time is None and nft is not None:
            quote.next_funding_time = float(nft)

    async def _enrich_statistics(self, quote: Quote, exchange) -> None:
        """Enrich a single Quote with 24h volume / open interest (single call).

        Uses ``exchange.fetch_market_statistics``, which for Hyperliquid reads
        the raw ``/info`` endpoint so HIP-3 markets are covered (ccxt's unified
        ticker methods raise on HIP-3 symbols). Best-effort.
        """
        sym = quote.instrument.venue_symbol
        try:
            stats = await exchange.fetch_market_statistics([sym])
        except Exception:
            logger.warning(
                "Failed to fetch statistics for %s on %s",
                sym,
                quote.instrument.venue,
                exc_info=True,
            )
            return
        self._apply_statistics(quote, stats.get(sym, {}))

    async def close(self) -> None:
        if self._cache is not None:
            await self._cache.close()

    # ------------------------------------------------------------------
    # Batch fetch
    # ------------------------------------------------------------------

    async def fetch_many(self, instruments: list[Instrument], depth: int = 20) -> list[Quote | None]:
        """
        Fetch Quotes for multiple instruments concurrently.

        A single instrument failure will not fail the whole batch — None is
        returned in that slot.  List length matches input order.

        For perp instruments, funding rates are batch-fetched per venue
        (one *fetch_funding_rates* call per venue) rather than individually,
        reducing N REST calls to 1 per venue.
        """

        # Phase 1: fetch orderbook quotes concurrently (no funding enrichment)
        async def _fetch_one(instr: Instrument) -> Quote | None:
            try:
                return await self.fetch(instr, depth, enrich_funding=False, enrich_statistics=False)
            except Exception:
                logger.warning(
                    "Failed to fetch quote for %s on %s",
                    instr.venue_symbol,
                    instr.venue,
                    exc_info=True,
                )
                return None

        results = await asyncio.gather(*[_fetch_one(i) for i in instruments])
        quotes: list[Quote | None] = list(results)

        # Phase 2: batch funding rates by venue for perp instruments
        perp_by_venue: dict[str, list[tuple[int, Quote]]] = {}
        for idx, (instr, q) in enumerate(zip(instruments, quotes, strict=True)):
            if q is not None and instr.market_type == "perp":
                perp_by_venue.setdefault(instr.venue, []).append((idx, q))

        for venue, pairs in perp_by_venue.items():
            exchange = self._exchanges.get(venue)
            if exchange is None:
                continue
            symbols = [instruments[idx].venue_symbol for idx, _q in pairs]
            try:
                fr_data = await exchange.fetch_funding_rates(symbols)
            except Exception:
                logger.warning(
                    "Batch funding rate fetch failed for %s",
                    venue,
                    exc_info=True,
                )
                continue  # Quotes keep None funding — best-effort

            # Distribute results back to each Quote
            for idx, quote in pairs:
                sym = instruments[idx].venue_symbol
                entry = fr_data.get(sym, {}) if isinstance(fr_data, dict) else {}
                nft = entry.get("nextFundingTimestamp")
                next_ft: float | None = None
                if isinstance(nft, (int, float)) and nft > 0:
                    next_ft = nft / 1000.0
                self._apply_funding(quote, entry.get("fundingRate"), next_ft)

        # Phase 3: batch 24h volume + open interest (and backfill HIP-3 funding)
        # by venue, via exchange.fetch_market_statistics.  For Hyperliquid this
        # reads the raw /info endpoint so HIP-3 markets are covered (ccxt's
        # unified fetch_tickers raises on HIP-3 symbols). Best-effort per venue.
        ticks_by_venue: dict[str, list[tuple[Instrument, Quote]]] = {}
        for instr, q in zip(instruments, quotes, strict=True):
            if q is not None:
                ticks_by_venue.setdefault(instr.venue, []).append((instr, q))

        for venue, pairs in ticks_by_venue.items():
            exchange = self._exchanges.get(venue)
            if exchange is None:
                continue
            symbols = [instr.venue_symbol for instr, _q in pairs]
            try:
                stats_data = await exchange.fetch_market_statistics(symbols)
            except Exception:
                logger.warning(
                    "Batch statistics fetch failed for %s",
                    venue,
                    exc_info=True,
                )
                continue  # Quotes keep None volume/OI — best-effort

            for instr, quote in pairs:
                self._apply_statistics(quote, stats_data.get(instr.venue_symbol, {}))

        return quotes


def _parse_orderbook_side(raw_side: list) -> list[tuple[float, float]]:
    """
    Normalise orderbook side data into list[(price, qty)].

    Handles both ccxt-style [[price, qty], ...] and list-of-tuples formats.
    """
    result = []
    for entry in raw_side:
        if isinstance(entry, (list, tuple)):
            result.append((float(entry[0]), float(entry[1])))
        else:
            logger.warning("Unexpected orderbook entry format: %r", entry)
    return result
