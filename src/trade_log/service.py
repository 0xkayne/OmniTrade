"""Manual journal application service shared by CLI and injected bot access."""

from __future__ import annotations

from datetime import datetime, timezone
from math import isfinite
from typing import NamedTuple

from src.persistence.store import PersistenceStore
from src.trade_log.export import to_csv, to_json
from src.trade_log.models import TradeRecord


class TradeExport(NamedTuple):
    text: str
    count: int


class TradeLogService:
    """Validate and persist manual records; never submit exchange orders."""

    def __init__(self, store: PersistenceStore):
        self._store = store

    async def record(self, **values) -> TradeRecord:
        record = TradeRecord(**values)
        if record.side not in ("buy", "sell"):
            raise ValueError("Trade side must be buy or sell")
        if not record.symbol.strip() or not all(isfinite(v) and v > 0 for v in (record.qty, record.price)):
            raise ValueError("Trade symbol and positive finite quantity/price are required")
        if record.fee_usd is not None and (not isfinite(record.fee_usd) or record.fee_usd < 0):
            raise ValueError("Trade fee must be finite and nonnegative")
        if not isfinite(record.notional_usd()) or (record.pnl_usd is not None and not isfinite(record.pnl_usd)):
            raise ValueError("Trade notional and PnL must be finite")
        record.symbol = record.symbol.strip().upper()
        record.venue = record.venue.strip() if record.venue else None
        if not record.id.strip():
            raise ValueError("Trade id must not be empty")
        timestamp = datetime.fromisoformat(record.ts.replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            raise ValueError("Trade timestamp must include a timezone")
        record.ts = timestamp.astimezone(timezone.utc).isoformat()
        data = record.to_dict()
        data["trade_id"] = data.pop("id")
        async with self._store.transaction():
            existing = await self._store.get_trade(record.id)
            if existing is not None:
                # Explicit IDs make replayed bot updates idempotent without
                # silently overwriting a different manual record.
                compared = record.to_dict()
                if "ts" not in values or values["ts"] is None:
                    compared.pop("ts")
                if values.get("pnl_usd") is None:
                    compared.pop("pnl_usd")
                if any(existing.get(key) != value for key, value in compared.items()):
                    raise ValueError(f"Trade id already exists with different facts: {record.id}")
                return TradeRecord.from_dict(existing)
            if record.side == "sell":
                buy = await self._store.find_unmatched_trade(
                    symbol=record.symbol, venue=record.venue, side="buy", qty=record.qty, before_ts=record.ts
                )
                if buy is not None:
                    data["matched_buy_id"] = buy["id"]
                    if record.pnl_usd is None:
                        data["pnl_usd"] = (
                            (record.price - buy["price"]) * record.qty - (record.fee_usd or 0) - (buy["fee_usd"] or 0)
                        )
                        if not isfinite(data["pnl_usd"]):
                            raise ValueError("Calculated trade PnL must be finite")
            await self._store.record_trade(**data)
            saved = await self._store.get_trade(record.id)
        if saved is None:
            raise RuntimeError(f"Recorded journal entry cannot be read: trade_id={record.id}")
        return TradeRecord.from_dict(saved)

    async def list(self, *, tag: str | None = None, limit: int = 200) -> list[dict]:
        if limit <= 0:
            raise ValueError("Journal row limit must be positive")
        return await self._store.list_trades(tag=tag, limit=limit)

    async def export(self, *, fmt: str = "csv", tag: str | None = None) -> TradeExport:
        if fmt not in ("csv", "json"):
            raise ValueError("Journal export format must be csv or json")
        rows = await self._store.list_trades(tag=tag, limit=None)
        return TradeExport(to_json(rows) if fmt == "json" else to_csv(rows), len(rows))
