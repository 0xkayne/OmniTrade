"""Load a user watchlist at the configuration boundary."""

from pathlib import Path

import yaml

from src.market.watchlist import DEFAULT_QUOTE_PREFERENCE, WatchItem


def load_watchlist(path: Path) -> list[WatchItem]:
    """Parse ``config/watchlist.yaml`` into a list of :class:`WatchItem`.

    Schema (top-level ``watchlist:`` list of dicts)::

        watchlist:
          - symbol: BTC
            tag: 龙头
          - symbol: SOL
            tag: 公链
            market_type: perp
            quote_preference: [USDT, USDC, USD]
    """
    if not path.exists():
        raise FileNotFoundError(f"Watchlist config not found at {path.absolute()}. Check the shared runtime profile.")
    with open(path) as f:
        data = yaml.safe_load(f) or {}

    items: list[WatchItem] = []
    for raw in data.get("watchlist", []):
        if "symbol" not in raw or "tag" not in raw:
            raise ValueError(f"Each watchlist entry needs 'symbol' and 'tag': {raw!r}")
        items.append(
            WatchItem(
                symbol=str(raw["symbol"]).upper(),
                tag=str(raw["tag"]),
                venue=str(raw["venue"]) if raw.get("venue") else None,
                market_type=str(raw.get("market_type", "perp")),
                quote_preference=[q.upper() for q in raw.get("quote_preference", DEFAULT_QUOTE_PREFERENCE)],
            )
        )
    return items
