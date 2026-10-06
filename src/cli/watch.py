"""Independent Omnitrade application entrypoint."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path

import typer

from src.cli.common import _global_options, console
from src.market.instrument import NetworkType

logger = logging.getLogger(__name__)

# ── watch command group ────────────────────────────────────────────

app = typer.Typer(name="omnitrade-watch", help="Price watch and Telegram.", no_args_is_help=True)
app.callback()(_global_options)


@app.command(name="migrate-candles")
def watch_migrate_candles(
    mapping: Path = typer.Option(..., "--mapping", help="Explicit identities for legacy candle series"),
) -> None:
    """Import identity-qualified historical candles without deleting legacy data."""
    from src.cli.bootstrap import build_store
    from src.cli.config import read_yaml_mapping
    from src.persistence.candles import CandleKey

    try:
        rows = read_yaml_mapping(mapping).get("candles", [])
        if not isinstance(rows, list) or not rows:
            raise ValueError("Mapping requires a nonempty candles list")
        imports = []
        for row in rows:
            values = dict(row)
            asset = values.pop("asset")
            derived = values.pop("derived", False)
            key = CandleKey(**values)
            if not asset or derived != bool(key.source_interval):
                raise ValueError("Derived candle mappings require their actual source_interval")
            imports.append((key, asset, derived))
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise typer.BadParameter(f"Invalid candle mapping: {exc}") from exc

    async def _migrate() -> int:
        store = await build_store()
        try:
            count = 0
            for key, asset, derived in imports:
                count += await store.import_legacy_candles(key, asset=asset, derived=derived)
            return count
        finally:
            await store.close()

    console.print(f"Imported {asyncio.run(_migrate())} candle rows; legacy records retained.")


@app.command(name="run")
def watch_run(
    interval: int = typer.Option(600, "--interval", help="Seconds between scans"),
    timeframe: str = typer.Option("5m", "--timeframe", help="OHLCV candle timeframe"),
    strategy: str = typer.Option("pair_band", "--strategy", help="Strategy name"),
    window_days: int = typer.Option(5, "--window-days", help="Lookback window in days"),
    history_days: int = typer.Option(
        365, "--history-days", help="Startup seed horizon in days (only used when the store has no candles yet)"
    ),
    seed_intervals: str = typer.Option(
        "5m,1h,4h,1d",
        "--seed-intervals",
        help="Comma-separated candle intervals to seed at startup",
    ),
    mtf_interval: str = typer.Option(
        "1d", "--mtf-interval", help="Coarse interval for the MTF buy gate (empty to disable)"
    ),
    mtf_sma: int = typer.Option(10, "--mtf-sma", help="SMA lookback (in coarse bars) for the MTF buy gate"),
    buy_drawdown_pct: float = typer.Option(
        0.10, "--buy-drop-pct", help="Alert BUY when price falls >= buy-drop-pct from window high"
    ),
    sell_rise_pct: float = typer.Option(
        0.15, "--sell-rise-pct", help="Alert SELL when price rises >= sell-rise-pct above buy price"
    ),
    signal_cooldown_hours: float = typer.Option(
        6.0, "--signal-cooldown-hours", help="Min interval between same-direction signals per asset"
    ),
    telegram_cmd_interval: int = typer.Option(
        120, "--telegram-cmd-interval", help="Seconds between Telegram command polls (subscribe/unsubscribe)"
    ),
    heartbeat: int = typer.Option(14400, "--heartbeat", help="Seconds between liveness heartbeats (default 4h)"),
    network: str = typer.Option(None, "--network", help="testnet or mainnet (default: exchanges.yaml)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Evaluate alerts without sending Telegram"),
) -> None:
    """Run the price-watch daemon (Ctrl+C to stop)."""
    from src.cli.bootstrap import build_price_watcher

    async def _run() -> None:
        w = await build_price_watcher(
            target_network=NetworkType(network) if network else None,
            interval_seconds=interval,
            timeframe=timeframe,
            strategy=strategy,
            window_days=window_days,
            history_days=history_days,
            seed_intervals=[s.strip() for s in seed_intervals.split(",") if s.strip()],
            mtf_interval=mtf_interval,
            mtf_sma=mtf_sma,
            buy_drawdown_pct=buy_drawdown_pct,
            sell_rise_pct=sell_rise_pct,
            signal_cooldown_hours=signal_cooldown_hours,
            telegram_cmd_interval_seconds=telegram_cmd_interval,
            heartbeat_interval_seconds=heartbeat,
            dry_run=dry_run,
        )
        watcher_ref["watcher"] = w
        try:
            await w.run()
        finally:
            await w.close()

    watcher_ref: dict = {}
    try:
        asyncio.run(_run())
    except (ValueError, OSError) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    except KeyboardInterrupt:
        console.print("\n[dim]Price watch daemon stopped.[/dim]")
        # Ctrl+C tears down the daemon's event loop, so a notice sent inside run()
        # would be dropped before the Telegram request completes. Send the "stopped"
        # notice in a fresh loop; TelegramSender builds its own session, independent
        # of the closed loop.
        w = watcher_ref.get("watcher")
        if w is not None:
            try:
                asyncio.run(
                    w._notify("🔴 价格监控已停止 · " + datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
                )
            except Exception:
                logger.exception("failed to send stop notice")


@app.command(name="backfill")
def watch_backfill(
    timeframe: str = typer.Option("5m", "--timeframe", help="OHLCV candle timeframe"),
    window_days: int = typer.Option(5, "--window-days", help="Lookback window in days"),
    history_days: int = typer.Option(
        365, "--history-days", help="Startup seed horizon in days (only used when the store has no candles yet)"
    ),
    seed_intervals: str = typer.Option(
        "5m,1h,4h,1d",
        "--seed-intervals",
        help="Comma-separated candle intervals to seed",
    ),
    network: str = typer.Option(None, "--network", help="testnet or mainnet (default: exchanges.yaml)"),
) -> None:
    """Backfill the candle window for every watchlist asset."""
    from src.cli.bootstrap import build_price_watcher

    async def _bf() -> None:
        watcher = await build_price_watcher(
            target_network=NetworkType(network) if network else None,
            timeframe=timeframe,
            window_days=window_days,
            history_days=history_days,
            seed_intervals=[s.strip() for s in seed_intervals.split(",") if s.strip()],
            dry_run=True,
        )
        try:
            await watcher.backfill()
        finally:
            await watcher.close()

    asyncio.run(_bf())
    console.print("\n[green]Backfill complete.[/green]")
