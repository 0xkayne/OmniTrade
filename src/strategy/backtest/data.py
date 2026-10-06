"""Backtest data loader: read shared persisted OHLCV for the watchlist symbols."""

from __future__ import annotations

import time

from src.market.candles import CandleService
from src.market.mtf import interval_ms, iso_ms
from src.market.watchlist import WatchItem


class BacktestDataLoader:
    """Read candles for the watchlist from the shared :class:`CandleService` store.

    Reuses the same persisted ``market_candles`` set the live watcher writes, so a
    backtest replays the exact data the watcher has accumulated (fetching the same
    way: Hyperliquid -> Binance, incremental gap-fill).
    """

    def __init__(
        self,
        service: CandleService,
        days: int = 30,
        mtf_intervals: tuple[str, ...] = ("1d",),
    ) -> None:
        self._service = service
        self._days = days
        self._mtf_intervals = mtf_intervals

    async def load(self, watchlist: list[WatchItem]) -> dict[str, dict]:
        """Return ``{instrument_key: {"base": rows, "coarse": {iv: rows}, "derived": {iv: rows}}}``.

        ``coarse`` is each MTF interval read back from the store (deep history); ``derived``
        is freshly aggregated from the symbol's complete base bars, covering the requested
        window and persisted with an additional source-interval identity.
        """
        data: dict[str, dict] = {}
        now_ms = int(time.time() * 1000)
        step_ms = interval_ms(self._service.timeframe)
        for item in watchlist:
            base = await self._service.ensure_filled(item, since_days=self._days)
            if base is None or not base.resolvable:
                continue
            coarse: dict[str, list[dict]] = {}
            derived: dict[str, list[dict]] = {}
            for iv in self._mtf_intervals:
                r = await self._service.ensure_instrument(base.instrument, since_days=self._days, timeframe=iv)
                if r is not None and r.resolvable:
                    coarse[iv] = r.rows
                derived[iv] = await self._service.ensure_derived(base.instrument, iv, since_days=self._days)
            data["|".join(base.instrument.instrument_key)] = {
                "base": [row for row in base.rows if iso_ms(row["ts"]) + step_ms <= now_ms],
                "coarse": coarse,
                "derived": derived,
                "instrument_key": base.instrument.instrument_key,
            }
        return data
