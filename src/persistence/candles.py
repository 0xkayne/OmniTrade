"""Identity-qualified candle storage and explicit imports of legacy cache rows."""

from __future__ import annotations

from dataclasses import astuple, dataclass

from .transactions import serialized_store_operation


@dataclass(frozen=True)
class CandleKey:
    network: str
    venue: str
    market_type: str
    venue_symbol: str
    interval: str
    source_interval: str = ""

    def __post_init__(self) -> None:
        if self.network not in {"mainnet", "testnet"} or self.market_type not in {"spot", "perp"}:
            raise ValueError("Candle identity requires an explicit network and market type")
        if not all((self.venue, self.venue_symbol, self.interval)):
            raise ValueError("Candle identity requires venue, venue symbol and interval")


class CandleStoreMixin:
    """Store raw columns only; instrument interpretation belongs to the market layer."""

    @serialized_store_operation
    async def initialize_candle_cache(self) -> None:
        if getattr(self, "_candle_cache_initialized", False):
            return
        if self._db is None:
            raise RuntimeError("Initialize the persistence store before accessing candles")
        await self._db.execute(
            "CREATE TABLE IF NOT EXISTS market_candles ("
            "network TEXT NOT NULL,venue TEXT NOT NULL,market_type TEXT NOT NULL,"
            "venue_symbol TEXT NOT NULL,interval TEXT NOT NULL,source_interval TEXT NOT NULL DEFAULT '',"
            "ts TEXT NOT NULL,open REAL,high REAL,low REAL,close REAL,volume REAL,"
            "PRIMARY KEY(network,venue,market_type,venue_symbol,interval,source_interval,ts))"
        )
        await self._commit()
        self._candle_cache_initialized = True

    @serialized_store_operation
    async def save_candles(self, key: CandleKey, rows: list[dict]) -> int:
        await self.initialize_candle_cache()
        if not rows:
            return 0
        await self._db.executemany(
            "INSERT OR REPLACE INTO market_candles "
            "(network,venue,market_type,venue_symbol,interval,source_interval,ts,open,high,low,close,volume) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    *astuple(key),
                    row["ts"],
                    row.get("open"),
                    row.get("high"),
                    row.get("low"),
                    row.get("close"),
                    row.get("volume", 0.0),
                )
                for row in rows
            ],
        )
        await self._commit()
        return len(rows)

    @serialized_store_operation
    async def read_candles(self, key: CandleKey, since_ts: str = "1970-01-01T00:00:00+00:00") -> list[dict]:
        await self.initialize_candle_cache()
        cursor = await self._db.execute(
            "SELECT * FROM market_candles WHERE "
            "network=? AND venue=? AND market_type=? AND venue_symbol=? AND interval=? AND source_interval=? "
            "AND ts>=? ORDER BY ts",
            (*astuple(key), since_ts),
        )
        return [dict(row) for row in await cursor.fetchall()]

    @serialized_store_operation
    async def candle_edge(self, key: CandleKey, *, latest: bool = True) -> dict | None:
        await self.initialize_candle_cache()
        direction = "DESC" if latest else "ASC"
        cursor = await self._db.execute(
            "SELECT * FROM market_candles WHERE "
            "network=? AND venue=? AND market_type=? AND venue_symbol=? AND interval=? AND source_interval=? "
            f"ORDER BY ts {direction} LIMIT 1",
            astuple(key),
        )
        row = await cursor.fetchone()
        return dict(row) if row is not None else None

    @serialized_store_operation
    async def import_legacy_candles(self, key: CandleKey, *, asset: str, derived: bool = False) -> int:
        """Copy rows under operator-supplied identity; leave old and newer cache rows intact.

        Historical rows have no network or product metadata. Calling this method is
        an explicit assertion of that missing identity. Derived imports additionally
        require the actual source interval; it cannot be recovered from the old table.
        """
        await self.initialize_candle_cache()
        if not asset or derived != bool(key.source_interval):
            raise ValueError("Supply asset and a source interval only for an explicit derived import")
        table = "derived_candles" if derived else "watch_candles"
        volume = "volume" if derived else "0.0"
        cursor = await self._db.execute(
            "INSERT OR IGNORE INTO market_candles "
            "(network,venue,market_type,venue_symbol,interval,source_interval,ts,open,high,low,close,volume) "
            f"SELECT ?,?,?,?,?,?,ts,open,high,low,close,{volume} FROM {table} "
            "WHERE asset=? AND venue=? AND interval=?",
            (*astuple(key), asset, key.venue, key.interval),
        )
        await self._commit()
        return cursor.rowcount
