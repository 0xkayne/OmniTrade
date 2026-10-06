---
status: current
authority: normative
owner: project maintainers
updated: 2026-10-04
applies_to: src/market/
---

# Market Layer

The Market layer (`src/market/`) abstracts away venue-specific, quote-specific, and product-specific differences. It defines complete instrument identities and normalized observations shared by functional modules and the execution kernel. Raw protocol details remain inside each CCXT or native adapter.

## Layer map

<figure markdown="span">
  <img src="../../../assets/base-market-layer.svg" alt="base-market-layer" width="100%">
</figure>

（图源码 `docs/assets/base-market-layer.dot`，重新生成：`scripts/render_diagrams.sh base-market-layer`）

**方向是这张图的要点。** `exchange → market` 是合法的（适配器负责把 venue 原始数据构造成领域对象），
`market → exchange` 一律禁止——`QuoteFetcher` 只对交易所对象做鸭子类型调用，需要类型标注时
在本层声明 `Protocol`。这条规则由 `tests/test_architecture.py::test_only_allowed_dependency_edges_exist`
断言。`NetworkType` 定义在 `instrument.py` 而非 `exchange/`，正是解开曾经那个环的关键。

## Core concepts

### Asset

```python
@dataclass(frozen=True)
class Asset:
    symbol: str   # "BTC", "USDT", "ETH"
    kind: str = "crypto"
```

An `Asset` is a user-facing handle — the thing you want to trade. It is **not** bound to any venue or quote currency. Frozen (hashable) so it can be used as a dict key.

### Instrument

```python
@dataclass(frozen=True)
class Instrument:
    venue: str                      # "binance", "hyperliquid", "arcus"
    network: NetworkType            # TESTNET or MAINNET
    market_type: Literal["spot", "perp"]
    base: Asset                     # Asset("BTC")
    quote: Asset                    # Asset("USDT")
    venue_symbol: str               # native symbol; format is venue-specific
    min_qty: float = 0.0
    qty_step: float = 0.0
    price_step: float = 0.0
    min_notional: float = 0.0
    taker_fee_rate: float = 0.0
    maker_fee_rate: float = 0.0
    contract_size: float = 1.0      # native contract multiplier; semantics depend on is_inverse
    is_inverse: bool = False
    listing_status: str = "trading"
    max_leverage: float | None = None
    settlement_asset: Asset | None = None
    quantity_unit: Literal["base", "contracts"] = "base"
```

An `Instrument` is the system's **minimum tradable unit**, uniquely identified by the tuple
`(venue, network, market_type, venue_symbol)`. Base, quote, settlement asset, and quantity unit
are selection attributes carried by that venue-native identity.

Key methods:
- `round_qty(amount)` — round to `qty_step` precision
- `round_price(price)` — round to `price_step` precision
- `required_margin(notional_usd, leverage)` — compute margin for perp positions

`settlement_asset` stores the settlement currency; `quantity_unit` is `base` or `contracts`.
Native quantities determine venue rounding and fill completion. Inverse contract notional is
native contracts × contract size; its base equivalent depends on the execution price.
Market identity is `(venue, network, market_type, venue_symbol)`. Registry selection defaults
perpetuals to linear unless inverse is explicit, and can filter settlement assets. Cache loading
selects the adapter network and rebuilds insufficient legacy metadata.
Instrument construction rejects nonfinite constraints, negative minima/steps/taker fees,
and invalid contract sizes or leverage. Finite maker rebates remain supported.

### InstrumentRegistry

```python
class InstrumentRegistry:
    def __init__(self, ttl_hours: int = 24): ...
    async def load_all(self, exchanges, store=None) -> None: ...
    async def refresh(self, exchanges) -> None: ...
    def find_one(self, *, base, venue, market_type, quote_preference) -> Instrument | None: ...
    def list_instruments(self, *, base=None, market_type=None, venue=None) -> list[Instrument]: ...
    def is_stale(self) -> bool: ...
```

The registry is loaded at startup from each venue adapter's `list_markets()` API, whether that adapter uses CCXT or a native protocol. Results are cached in SQLite with a 24-hour TTL. On subsequent starts, instruments load from the local cache (fast) instead of hitting exchange APIs.
Loading a cached snapshot preserves its original age. Forced refresh updates only the
configured venue/network identities, preserving other programs' cached market universes.

**`find_one()`** is the critical method — given a base asset, venue, market type, and ordered quote preferences, it returns the best-matching instrument. For example:

```python
# For "BTC spot on Binance, prefer USDT then USDC"
registry.find_one(
    base="BTC", venue="binance", market_type="spot",
    quote_preference=["USDT", "USDC"]
)
# → Instrument(venue="binance", base=Asset("BTC"), quote=Asset("USDT"), ...)
```

### Quote

```python
@dataclass
class Quote:
    instrument: Instrument
    fetched_at: float
    bid_price: float
    bid_size: float
    ask_price: float
    ask_size: float
    mid_price: float
    taker_fee_rate: float
    maker_fee_rate: float
    funding_rate: float | None = None       # perp only
    next_funding_time: float | None = None  # perp only
    open_interest: float | None = None

    def estimate_fill(self, amount_base, side) -> EstimatedFill: ...
```

A `Quote` is a point-in-time snapshot of one instrument's top of book. The `estimate_fill()` method walks the order book depth to compute:

```python
@dataclass
class EstimatedFill:
    avg_price: float              # volume-weighted average price
    slippage_pct: float           # from mid-price
    depth_consumed_levels: int    # how deep into the book
    filled_fully: bool            # does size fit within available depth?
```

### QuoteFetcher

```python
class QuoteFetcher:
    def __init__(self, exchanges, cache=None): ...
    async def fetch(self, instrument, depth=20, *, enrich_funding=True) -> Quote: ...
    async def fetch_many(self, instruments, depth=20) -> list[Quote | None]: ...
```

Fetches real-time order book snapshots. `fetch_many()` uses `asyncio.gather` for concurrent fetching — a single failure returns `None` in that slot (list length preserved) rather than failing the entire batch.

When `enrich_funding=True` (default), perp quotes include the current funding rate and next funding timestamp from the exchange.

### FundingRateCache

```python
class FundingRateCache:
    def get(self, venue, symbol) -> dict | None: ...
    def all_rates(self) -> list[dict]: ...
    async def refresh(self, instruments) -> None: ...
```

Polled funding rate cache (TTL 60s). Used by the funding arbitrage scanner.


## Shared candle data and point-in-time context

`Bar` in `src/market/bars.py` is a neutral OHLC observation with timestamp and context.
`WatchItem` in `src/market/watchlist.py` describes a requested asset, market, quote preference
and optional venue; YAML loading belongs to the CLI configuration boundary.
Trading signals, positions, PairBand and the policy to block buys in a downtrend remain in L3.

`CandleService` provides two access paths:

- `ensure_filled(item, ...)` resolves a monitoring/watchlist item using the configured venue
  preference and returns the resolved Instrument with its rows. A transient fetch failure
  remains retryable; an unresolvable asset is reported separately.
- `ensure_instrument(instrument, ...)` fetches only that exact trading instrument. Live strategies
  cannot silently substitute another exchange or a perpetual series for a spot series.

The shared `market_candles` cache key is network, venue, market_type, venue_symbol and interval.
Derived series additionally include source_interval, so a 1h aggregation from 5m and from 15m
remain different caches. `CandleStoreMixin` stores raw columns; CandleService translates an
Instrument to the persistence `CandleKey`.

`seed_days` controls initial fetching depth; `since_days` controls the returned window.
Incremental fills preserve the existing retry, pagination and restart-gap behavior.
`ensure_derived(instrument, interval, since_days=...)` recalculates the requested source
window using the service's base timeframe. Only complete contiguous source buckets are
returned; incomplete boundary buckets cannot replace full independently fetched candles.
Derived rows are persisted with source identity, but previous derived cache rows are never
trusted as decision inputs. Corrections written by another process therefore appear on the
next calculation without stale tails or extra invalidation metadata.

`src/market/mtf.py` contains aggregation, merged coarse series and `bar_contexts`.
Only completed coarse buckets enter the trend at each base timestamp. This data calculation
is shared by monitoring, simulation and real execution; the buying rule itself is injected
from `src/strategy/mtf.py`.
Weekly buckets start on Monday UTC. A flat coarse series is neutral. Batched contexts use
indexed timestamps rather than rescanning the entire coarse history for each base bar.

Legacy `watch_candles` and `derived_candles` are preserved. Their missing network/product
metadata is never inferred during ordinary reads. `import_legacy_candles` requires explicit
identity, and derived imports additionally require the source interval. It copies matching
rows without replacing existing qualified cache data. Fresh fetching is the other migration
path. Tests cover every identity dimension and preservation of legacy rows in
`tests/market/test_candle_cache.py`.

## Linear perpetual pair discovery

`PairMatcher` discovers trading linear perpetual instruments with the same base on different
venues and the same network. Native contract multipliers may differ; inverse contracts are
excluded. Matching does not imply equal native order quantities: the arbitrage module must
compute a common base quantity representable by both instruments' native steps before
submitting its execution request. This division is covered by the pair matcher and arbitrage
sizing tests.
