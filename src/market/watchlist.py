"""Watchlist model — the user's tagged asset list (config/watchlist.yaml)."""

from __future__ import annotations

from dataclasses import dataclass, field

DEFAULT_QUOTE_PREFERENCE = ["USDT", "USDC", "USD"]


@dataclass(frozen=True)
class WatchItem:
    """One watchlist asset with a user-assigned category label."""

    symbol: str
    tag: str
    market_type: str = "perp"
    venue: str | None = None
    quote_preference: list[str] = field(default_factory=lambda: list(DEFAULT_QUOTE_PREFERENCE))
