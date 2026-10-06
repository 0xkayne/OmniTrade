"""Build the Orchestrator from config files or injected mocks."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from src.cli.config import load_exchange_configuration, read_yaml_mapping
from src.cli.runtime import get_database_path, get_runtime_config

if TYPE_CHECKING:
    from src.coordinator.orchestrator import Orchestrator
    from src.market.registry import InstrumentRegistry
    from src.persistence.store import PersistenceStore
    from src.price_watch.telegram import TelegramSender
    from src.price_watch.watcher import PriceWatcher

from src.market.instrument import NetworkType

logger = logging.getLogger(__name__)


async def _close_resources(exchanges: dict, store=None, cache=None) -> None:
    """Stop background cache first, then close owned resources without masking errors."""
    resources = [*exchanges.values(), *([store] if store is not None else [])]
    if cache is not None:
        try:
            await cache.close()
        except Exception:
            logger.error("Failed to stop application cache")
    for result in await asyncio.gather(*(resource.close() for resource in resources), return_exceptions=True):
        if isinstance(result, BaseException):
            logger.error("Failed to close application resource (%s)", type(result).__name__)


async def build_orchestrator(
    exchanges_config_path: Path | None = None,
    secrets_config_path: Path | None = None,
    sqlite_path: Path | None = None,
    jsonl_dir: Path | None = None,
    _exchanges: dict | None = None,
    _store: PersistenceStore | None = None,
    target_network: NetworkType | None = None,
    poll_interval_ms: int = 500,
    use_websocket: bool = True,
) -> Orchestrator:
    """
    Build a fully wired Orchestrator.

    1. Load exchanges.yaml + matching network credentials (skip if _exchanges provided)
    2. Create ExchangeFactory, initialise exchanges (skip if _exchanges provided)
    3. Build InstrumentRegistry, load all instruments
    4. Build QuoteFetcher
    5. Build PersistenceStore (skip if _store provided), initialise
    6. Build Orchestrator(registry, quote_fetcher, exchanges, store)
    7. Return

    target_network overrides the default_network from exchanges.yaml.
    _exchanges reuses already selected clients for the bounded Binance smoke flow
    and tests; _store supports tests. Neither is a public CLI parameter.
    """
    exchanges_config_path = (
        exchanges_config_path if exchanges_config_path is not None else get_runtime_config().exchanges
    )
    sqlite_path = sqlite_path if sqlite_path is not None else get_database_path()
    jsonl_dir = jsonl_dir if jsonl_dir is not None else get_runtime_config().audit
    from src.coordinator.orchestrator import Orchestrator
    from src.exchange.factory import ExchangeFactory
    from src.market.quote_fetcher import QuoteFetcher
    from src.market.registry import InstrumentRegistry
    from src.persistence.store import PersistenceStore

    risk_path = get_runtime_config().risk
    risk_data = read_yaml_mapping(risk_path).get("risk", {}) if risk_path.exists() else None
    if risk_data is not None and not isinstance(risk_data, dict):
        raise ValueError("risk must be a mapping")

    # 1. Initialise exchanges (or use injected)
    if _exchanges is not None:
        exchanges = _exchanges
    else:
        configs, secrets = load_exchange_configuration(
            exchanges_config_path,
            secrets_config_path,
            target_network=target_network,
        )
        exchanges = await ExchangeFactory.initialize_exchanges(configs, secrets)
        for name, exchange in exchanges.items():
            exchange.execution_account_id = str(configs[name].get("account_id", "default"))

    store = _store
    ob_cache = None
    try:
        # 2. Build PersistenceStore (needed early for instrument cache)
        if _store is not None:
            store = _store
        else:
            store = PersistenceStore(sqlite_path, jsonl_dir)
            await store.initialize()

        # 3. Build InstrumentRegistry (uses store for cache)
        registry = InstrumentRegistry()
        await registry.load_all(exchanges, store=store)

        # 4. Build QuoteFetcher with WebSocket orderbook cache
        from src.exchange.orderbook_cache import OrderbookCache

        ob_cache = None
        if use_websocket:
            # Build venue config list from loaded exchanges — the cache creates
            # its own ccxt.pro instances, decoupled from the main REST exchanges.
            venue_configs = [
                {
                    "name": name,
                    "network": exc.network_type.value,
                    **(
                        {
                            "market_families": getattr(exc, "market_families", ["spot", "usdm"]),
                            "rate_budget": getattr(exc, "rate_budget", None),
                        }
                        if name == "binance"
                        else {}
                    ),
                }
                for name, exc in exchanges.items()
                if name != "arcus"
            ]
            ob_cache = OrderbookCache(venue_configs)
            instruments_by_venue: dict[str, list] = {}
            for inst in registry.list_instruments():
                instruments_by_venue.setdefault(inst.venue, []).append(inst)
            try:
                await ob_cache.start(instruments_by_venue)
            except Exception as exc:
                logger.warning("Orderbook cache warmup failed (%s), using REST fallback", type(exc).__name__)
                await _close_resources({}, cache=ob_cache)
                ob_cache = None

        quote_fetcher = QuoteFetcher(exchanges, cache=ob_cache)

        risk_validator = None
        if risk_data is not None:
            from src.coordinator.risk import RiskValidator

            risk_validator = RiskValidator(store, risk_data, exchanges=exchanges)

        # 6. Build Orchestrator
        return Orchestrator(
            registry,
            quote_fetcher,
            exchanges,
            store,
            poll_interval_ms=poll_interval_ms,
            risk_validator=risk_validator,
            use_websocket=use_websocket,
        )
    except BaseException:
        await _close_resources(exchanges, store, ob_cache)
        raise


async def build_store(
    sqlite_path: Path | None = None,
    jsonl_dir: Path | None = None,
) -> PersistenceStore:
    """Build and initialise a standalone PersistenceStore (no exchanges needed)."""
    sqlite_path = sqlite_path if sqlite_path is not None else get_database_path()
    jsonl_dir = jsonl_dir if jsonl_dir is not None else get_runtime_config().audit
    from src.persistence.store import PersistenceStore

    store = PersistenceStore(sqlite_path, jsonl_dir)
    try:
        await store.initialize()
    except BaseException:
        await _close_resources({}, store)
        raise
    return store


async def build_arb_scanner(
    exchanges_config_path: Path | None = None,
    secrets_config_path: Path | None = None,
    sqlite_path: Path | None = None,
    jsonl_dir: Path | None = None,
    _exchanges: dict | None = None,
    target_network: NetworkType | None = None,
) -> tuple:
    """Build the funding rate arbitrage scanner components.

    Returns (exchanges, registry, store, cache, pair_matcher, comparator).
    """
    exchanges_config_path = (
        exchanges_config_path if exchanges_config_path is not None else get_runtime_config().exchanges
    )
    sqlite_path = sqlite_path if sqlite_path is not None else get_database_path()
    jsonl_dir = jsonl_dir if jsonl_dir is not None else get_runtime_config().audit
    from src.arbitrage.funding.comparator import FundingRateComparator
    from src.exchange.factory import ExchangeFactory
    from src.market.funding_rate_cache import FundingRateCache
    from src.market.pair_matcher import PairMatcher
    from src.market.registry import InstrumentRegistry
    from src.persistence.store import PersistenceStore

    if _exchanges is not None:
        exchanges = _exchanges
    else:
        configs, secrets = load_exchange_configuration(
            exchanges_config_path,
            secrets_config_path,
            target_network=target_network,
        )
        exchanges = await ExchangeFactory.initialize_exchanges(configs, secrets)
        for name, exchange in exchanges.items():
            exchange.execution_account_id = str(configs[name].get("account_id", "default"))

    store = PersistenceStore(sqlite_path, jsonl_dir)
    cache = None
    try:
        await store.initialize()
        registry = InstrumentRegistry()
        await registry.load_all(exchanges, store=store)

        cache = FundingRateCache(exchanges)
        pair_matcher = PairMatcher(registry)
        comparator = FundingRateComparator()

        return exchanges, registry, store, cache, pair_matcher, comparator
    except BaseException:
        await _close_resources(exchanges, store, cache)
        raise


async def build_price_watcher(
    exchanges_config_path: Path | None = None,
    secrets_config_path: Path | None = None,
    sqlite_path: Path | None = None,
    jsonl_dir: Path | None = None,
    watchlist_path: Path | None = None,
    target_network: NetworkType | None = None,
    interval_seconds: int = 600,
    timeframe: str = "5m",
    strategy: str = "pair_band",
    window_days: int = 5,
    history_days: int = 365,
    seed_intervals: list[str] | None = None,
    mtf_interval: str = "1d",
    mtf_sma: int = 10,
    buy_drawdown_pct: float = 0.10,
    sell_rise_pct: float = 0.15,
    signal_cooldown_hours: float = 6.0,
    telegram_cmd_interval_seconds: int = 120,
    heartbeat_interval_seconds: int = 14400,
    dry_run: bool = False,
    _exchanges: dict | None = None,
    _store: PersistenceStore | None = None,
    _telegram: TelegramSender | None = None,
    common_secrets_config_path: Path | None = None,
) -> PriceWatcher:
    """Build the price-watch daemon (exchanges, registry, store, watchlist, telegram).

    ``_exchanges`` / ``_store`` / ``_telegram`` are DI injection for tests only.
    Telegram reads ``common_secrets_config_path`` (default: ``secrets.yaml``
    beside the exchanges config) unless ``dry_run`` is True.
    """
    exchanges_config_path = (
        exchanges_config_path if exchanges_config_path is not None else get_runtime_config().exchanges
    )
    sqlite_path = sqlite_path if sqlite_path is not None else get_database_path()
    jsonl_dir = jsonl_dir if jsonl_dir is not None else get_runtime_config().audit
    watchlist_path = watchlist_path if watchlist_path is not None else get_runtime_config().watchlist
    from src.cli.watchlist import load_watchlist
    from src.exchange.factory import ExchangeFactory
    from src.market.registry import InstrumentRegistry
    from src.persistence.store import PersistenceStore
    from src.price_watch.telegram import TelegramSender
    from src.price_watch.watcher import PriceWatchConfig, PriceWatcher

    # Validate static inputs before opening exchange sessions.
    watchlist = load_watchlist(watchlist_path)

    # Telegram sender (or injected).
    telegram = _telegram
    if telegram is None and not dry_run:
        common_path = common_secrets_config_path or exchanges_config_path.parent / "secrets.yaml"
        secrets_data = read_yaml_mapping(common_path)
        tg = secrets_data.get("telegram", {})
        if not isinstance(tg, dict):
            raise ValueError(f"telegram must be a mapping: {common_path}")
        if tg.get("bot_token") and tg.get("chat_id"):
            chat_ids = tg["chat_id"]
            if isinstance(chat_ids, (str, int)):
                chat_ids = [chat_ids]
            if not isinstance(chat_ids, list) or not all(isinstance(c, (str, int)) for c in chat_ids):
                raise ValueError("telegram.chat_id must be a chat ID or a list of chat IDs")
            telegram = TelegramSender(str(tg["bot_token"]), [str(c) for c in chat_ids])
        else:
            raise ValueError(f"telegram.bot_token / telegram.chat_id required in {common_path} when not in --dry-run")

    config = PriceWatchConfig(
        interval_seconds=interval_seconds,
        timeframe=timeframe,
        strategy=strategy,
        window_days=window_days,
        history_days=history_days,
        seed_intervals=seed_intervals if seed_intervals is not None else ["5m", "1h", "4h", "1d"],
        mtf_interval=mtf_interval,
        mtf_sma=mtf_sma,
        buy_drawdown_pct=buy_drawdown_pct,
        sell_rise_pct=sell_rise_pct,
        signal_cooldown_hours=signal_cooldown_hours,
        telegram_cmd_interval_seconds=telegram_cmd_interval_seconds,
        heartbeat_interval_seconds=heartbeat_interval_seconds,
        dry_run=dry_run,
    )
    from src.strategy.mtf import make_buy_prefilter
    from src.strategy.preview import create_signal_preview
    from src.trade_log.service import TradeLogService

    def evaluator_factory():
        evaluator = create_signal_preview(
            strategy,
            buy_drawdown_pct=buy_drawdown_pct,
            sell_rise_pct=sell_rise_pct,
            window_days=window_days,
            cooldown_hours=signal_cooldown_hours,
        )
        evaluator.buy_prefilter = make_buy_prefilter(mtf_interval, mtf_sma)
        return evaluator

    evaluator_factory()

    # 1. Initialise exchanges (or use injected)
    if _exchanges is not None:
        exchanges = _exchanges
    else:
        configs, secrets = load_exchange_configuration(
            exchanges_config_path,
            secrets_config_path,
            target_network=target_network,
        )
        exchanges = await ExchangeFactory.initialize_exchanges(configs, secrets)
        for name, exchange in exchanges.items():
            exchange.execution_account_id = str(configs[name].get("account_id", "default"))

    store = _store
    try:
        # 2. Persistence store (or injected)
        if _store is not None:
            store = _store
        else:
            store = PersistenceStore(sqlite_path, jsonl_dir)
            await store.initialize()

        # 3. Instrument registry — in-memory only (store=None so the watch never
        #    overwrites the shared `instruments` cache that Omnitrade's order pre-check uses).
        registry = InstrumentRegistry()
        await registry.load_all(exchanges, store=None)

        return PriceWatcher(
            exchanges,
            registry,
            store,
            watchlist,
            telegram,
            config,
            master_chat_ids=list(telegram.chat_ids) if telegram else [],
            evaluator_factory=evaluator_factory,
            journal=TradeLogService(store),
        )
    except BaseException:
        await _close_resources(exchanges, store)
        raise


async def build_backtest(
    exchanges_config_path: Path | None = None,
    secrets_config_path: Path | None = None,
    sqlite_path: Path | None = None,
    jsonl_dir: Path | None = None,
    watchlist_path: Path | None = None,
    target_network: NetworkType | None = None,
    symbols: list[str] | None = None,
) -> tuple[dict, InstrumentRegistry, list, PersistenceStore]:
    """Build exchanges + registry + (optionally filtered) watchlist + candle store.

    Instruments load in-memory only (``store=None`` for the registry) so the shared
    Omnitrade instrument cache is not clobbered. The persistence store is the shared
    candle store (``market_candles``) that the live watcher also writes to.
    ``symbols`` filters the watchlist to a subset.
    """
    exchanges_config_path = (
        exchanges_config_path if exchanges_config_path is not None else get_runtime_config().exchanges
    )
    sqlite_path = sqlite_path if sqlite_path is not None else get_database_path()
    jsonl_dir = jsonl_dir if jsonl_dir is not None else get_runtime_config().audit
    watchlist_path = watchlist_path if watchlist_path is not None else get_runtime_config().watchlist
    from src.cli.watchlist import load_watchlist
    from src.exchange.factory import ExchangeFactory
    from src.market.registry import InstrumentRegistry
    from src.persistence.store import PersistenceStore

    watchlist = load_watchlist(watchlist_path)
    if symbols:
        wanted = {s.upper() for s in symbols}
        watchlist = [i for i in watchlist if i.symbol in wanted]

    configs, secrets = load_exchange_configuration(
        exchanges_config_path,
        secrets_config_path,
        target_network=target_network,
    )
    exchanges = await ExchangeFactory.initialize_exchanges(configs, secrets)
    store = None
    try:
        registry = InstrumentRegistry()
        await registry.load_all(exchanges, store=None)  # in-memory only
        store = PersistenceStore(sqlite_path, jsonl_dir)
        await store.initialize()
        return exchanges, registry, watchlist, store
    except BaseException:
        await _close_resources(exchanges, store)
        raise


async def build_strategy_runner(settings: dict, *, target_network: NetworkType, execute: bool = False):
    """Assemble one spot task with explicit markets and a shared execution ledger."""
    from src.market.candles import CandleService
    from src.strategy.live import StrategyRunConfig, StrategyRunner

    values = dict(settings)
    selections = values.pop("instruments", [])
    if not selections:
        raise ValueError("Strategy configuration requires explicit instruments")
    if "execute" in values or "network" in values:
        raise ValueError("Select real execution and network explicitly on the command line")
    if "account_ids" in values:
        raise ValueError("Execution account identities come from the shared exchange profile")
    if not isinstance(selections, list) or any(
        not isinstance(item, dict) or not item.get("base") or not item.get("venue") for item in selections
    ):
        raise ValueError("instruments must be a list of mappings with base and venue")
    if any(item.get("market_type", "spot") != "spot" for item in selections):
        raise ValueError("The first live strategy runner supports spot only")
    try:
        config = StrategyRunConfig(**values, execute=execute)
    except TypeError as exc:
        raise ValueError(f"Invalid strategy configuration: {exc}") from exc
    from src.strategy.registry import get_strategy

    try:
        get_strategy(config.strategy, **({"window_days": config.window_days} | config.strategy_params))
    except TypeError as exc:
        raise ValueError(f"Invalid strategy parameters: {exc}") from exc
    orch = await build_orchestrator(target_network=target_network, use_websocket=False)
    try:
        instruments = []
        for item in selections:
            if item.get("market_type", "spot") != "spot":
                raise ValueError("The first live strategy runner supports spot only")
            instrument = orch.registry.find_one(
                base=item["base"],
                venue=item["venue"],
                market_type="spot",
                quote_preference=item.get("quote_preference", ["USDT", "USDC", "USD"]),
            )
            if instrument is None or instrument.network != target_network:
                raise ValueError(
                    f"Strategy instrument unavailable: {item['venue']} {item['base']} spot {target_network.value}"
                )
            if any(i.venue == instrument.venue and i.base == instrument.base for i in instruments):
                raise ValueError("A spot task may select only one quote market for each venue/base")
            instruments.append(instrument)
        from dataclasses import replace

        config = replace(
            config, account_ids={i.venue: str(orch.exchanges[i.venue].execution_account_id) for i in instruments}
        )
        candles = CandleService(orch.exchanges, orch.registry, orch.store, config.timeframe)
        return StrategyRunner(orch if execute else None, orch.store, candles, instruments, config), orch
    except BaseException:
        await orch.close()
        raise
