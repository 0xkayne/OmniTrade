"""Independent Omnitrade application entrypoint."""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

import typer
from rich.table import Table

from src.cli.common import EXIT_GENERAL_ERROR, EXIT_NEEDS_MANUAL, EXIT_REJECTED, _global_options, console
from src.cli.config import load_exchange_configuration
from src.market.instrument import NetworkType

app = typer.Typer(name="omnitrade-arb", help="Funding and price spread arbitrage.", no_args_is_help=True)
funding_app = typer.Typer(name="funding", help="Funding rate arbitrage.")
spread_app = typer.Typer(name="spread", help="Price spread arbitrage.")
app.add_typer(funding_app)
app.add_typer(spread_app)
app.callback()(_global_options)


@spread_app.command(name="recover")
def arb_recover(
    json_output: bool = typer.Option(False, "--json", help="Include saved execution and order identities as JSON"),
) -> None:
    """Inspect cycles blocking execution. Read-only; unresolved records remain blocked."""

    async def _inspect() -> list[dict]:
        from src.cli.bootstrap import _close_resources, build_store

        store = await build_store()
        try:
            rows = await store.list_execution_blocking_arbitrage_cycles()
            for row in rows:
                row["saved_orders"] = await store.get_arbitrage_cycle_legs(row["cycle_id"])
            return rows
        finally:
            await _close_resources({}, store=store)

    rows = asyncio.run(_inspect())
    if json_output:
        typer.echo(json.dumps(rows, indent=2, default=str))
        return
    if not rows:
        console.print("[dim]No arbitrage cycles are blocking execution.[/dim]")
        return
    table = Table(title="Arbitrage Cycles Blocking Execution")
    table.add_column("Cycle ID")
    table.add_column("Status")
    table.add_column("Reason")
    for row in rows:
        table.add_row(row["cycle_id"], row["status"], row.get("failure_reason") or "Unresolved saved exposure")
    console.print(table)
    console.print(
        "[yellow]Read-only inspection; manual review remains pending. Use --json for saved identities.[/yellow]"
    )


@funding_app.command(name="scan")
def arb_scan(
    base: str | None = typer.Option(None, "--base", help="Comma-separated base assets, e.g. BTC,ETH"),
    min_spread: float = typer.Option(0.0, "--min-spread", help="Minimum absolute funding rate spread"),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable JSON output"),
) -> None:
    """Scan funding rate spreads across all perp pairs on all venues."""
    from src.arbitrage.funding.comparator import FundingSpread

    async def _scan() -> list[FundingSpread]:
        from src.cli.bootstrap import _close_resources, build_arb_scanner

        _exchanges, _registry, store, cache, pair_matcher, comparator = await build_arb_scanner()

        from src.arbitrage.funding.monitor import FundingRateMonitor
        from src.arbitrage.funding.position_manager import HedgedPositionManager

        try:
            base_list = [b.strip() for b in base.split(",")] if base else None
            comparator._min_spread = min_spread
            monitor = FundingRateMonitor(
                registry=_registry,
                cache=cache,
                pair_matcher=pair_matcher,
                comparator=comparator,
                position_manager=HedgedPositionManager(store),
                store=store,
            )
            return await monitor.scan_once(base_filter=base_list)
        finally:
            await _close_resources(_exchanges, store, cache)

    spreads = asyncio.run(_scan())

    if json_output:
        data = [
            {
                "base": s.pair.base,
                "venue_a": s.pair.venue_a,
                "venue_b": s.pair.venue_b,
                "rate_a": s.rate_a,
                "rate_b": s.rate_b,
                "spread": s.spread,
                "spread_pct_annual": s.spread_pct_annual,
                "signal": s.signal,
            }
            for s in spreads
            if s.spread is not None
        ]
        typer.echo(json.dumps(data, indent=2, default=str))
        raise typer.Exit(0)

    # Rich table output
    if not spreads or all(s.spread is None for s in spreads):
        console.print("[yellow]No funding rate data available.[/yellow]")
        raise typer.Exit(1)

    table = Table(title="Funding Rate Arbitrage Scanner")
    table.add_column("Base", style="bold")
    table.add_column("Venue A", style="cyan")
    table.add_column("Rate A", justify="right")
    table.add_column("Venue B", style="cyan")
    table.add_column("Rate B", justify="right")
    table.add_column("Spread", justify="right")
    table.add_column("APR Est.", justify="right")
    table.add_column("Signal", style="bold")

    for s in spreads:
        if s.spread is None or s.rate_a is None or s.rate_b is None:
            continue
        rate_a_str = f"{s.rate_a * 100:.4f}%"
        rate_b_str = f"{s.rate_b * 100:.4f}%"
        spread_str = f"{s.spread * 100:.4f}%"
        apr_str = f"{s.spread_pct_annual:.2f}%" if s.spread_pct_annual is not None else "—"
        signal_style = _signal_style(s.signal)

        table.add_row(
            s.pair.base,
            s.pair.venue_a,
            rate_a_str,
            s.pair.venue_b,
            rate_b_str,
            spread_str,
            apr_str,
            signal_style,
        )

    console.print(table)
    console.print(f"\n[dim]{len(spreads)} pair(s) scanned.[/dim]")


@spread_app.command(name="testnet-smoke")
def arb_testnet_smoke(
    symbol: str = typer.Option("BTC", "--symbol", help="Base asset to check on selected venues"),
    market_type: str = typer.Option("perp", "--market", help="Market type: perp or spot"),
    venues: str = typer.Option("arcus,hyperliquid,binance", "--venues", help="Comma-separated venues"),
    account: bool = typer.Option(False, "--account", help="Read testnet balances when credentials are configured"),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable JSON output"),
) -> None:
    """Validate Arcus, Hyperliquid, and Binance testnet access without submitting orders."""
    from src.exchange.factory import ExchangeFactory

    async def _smoke() -> list[dict[str, Any]]:
        requested = tuple(dict.fromkeys(item.strip().lower() for item in venues.split(",") if item.strip()))
        supported = {"arcus", "hyperliquid", "binance"}
        if not requested or any(name not in supported for name in requested):
            raise RuntimeError(f"venues must be selected from {', '.join(sorted(supported))}")
        if market_type not in {"perp", "spot"}:
            raise RuntimeError("market must be perp or spot")
        # Smoke checks are explicitly read-only.  Build disabled adapters in
        # memory so a public testnet check never requires changing the repo
        # default, which remains disabled for live execution.
        selected, secrets = load_exchange_configuration(target_network=NetworkType.TESTNET, venues=requested)
        exchanges = await ExchangeFactory.initialize_exchanges(selected, secrets, fail_fast=True)
        rows: list[dict[str, Any]] = []
        try:
            for venue in requested:
                exchange = exchanges.get(venue)
                if exchange is None:
                    rows.append(
                        {
                            "venue": venue,
                            "network": "testnet",
                            "status": "unavailable",
                            "error": "adapter initialization failed",
                        }
                    )
                    continue
                markets = await exchange.list_markets()
                candidates = [
                    item
                    for item in markets
                    if item.base.symbol.upper() == symbol.upper()
                    and item.market_type == market_type
                    and item.listing_status == "trading"
                ]
                if not candidates:
                    rows.append(
                        {
                            "venue": venue,
                            "network": exchange.network_type.value,
                            "status": "no_market",
                            "error": f"no active {symbol.upper()} {market_type} market",
                        }
                    )
                    continue
                instrument = candidates[0]
                book = await exchange.fetch_orderbook(instrument.venue_symbol, limit=5)
                if venue == "arcus":
                    credentials_configured = bool(
                        getattr(exchange, "api_key", None) and getattr(exchange, "_signer", None)
                    )
                else:
                    credentials_configured = exchange.has_credentials()
                row: dict[str, Any] = {
                    "venue": venue,
                    "network": exchange.network_type.value,
                    "symbol": instrument.venue_symbol,
                    "market": instrument.market_type,
                    "status": "ok",
                    "bids": len(book.get("bids", [])),
                    "asks": len(book.get("asks", [])),
                    "order_capabilities": exchange.order_capabilities(instrument).__dict__,
                    "credentials_configured": credentials_configured,
                }
                if account and credentials_configured:
                    try:
                        balance = await exchange.fetch_balance()
                        row["account_status"] = "ok"
                        row["balance_assets"] = sorted(balance.get("free", balance.get("total", {})))
                    except Exception as exc:
                        row["account_status"] = "failed"
                        row["account_error"] = str(exc)
                elif account:
                    row["account_status"] = "skipped_no_credentials"
                rows.append(row)
        finally:
            for exchange in exchanges.values():
                with contextlib.suppress(Exception):
                    await exchange.close()
        return rows

    try:
        rows = asyncio.run(_smoke())
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        console.print(f"[red]Testnet smoke failed: {exc}[/red]")
        raise typer.Exit(EXIT_GENERAL_ERROR) from exc
    if any(row.get("status") != "ok" for row in rows):
        if json_output:
            typer.echo(json.dumps(rows, indent=2, default=str))
        else:
            console.print(rows)
        raise typer.Exit(EXIT_GENERAL_ERROR)
    if json_output:
        typer.echo(json.dumps(rows, indent=2, default=str))
    else:
        table = Table(title="Arcus + Hyperliquid + Binance Testnet Smoke")
        table.add_column("Venue")
        table.add_column("Network")
        table.add_column("Symbol")
        table.add_column("Market")
        table.add_column("Bids", justify="right")
        table.add_column("Asks", justify="right")
        for row in rows:
            table.add_row(
                row["venue"], row["network"], row["symbol"], row["market"], str(row["bids"]), str(row["asks"])
            )
        console.print(table)


@spread_app.command(name="testnet-canary")
def arb_testnet_canary(
    venue_a: str = typer.Option("arcus", "--venue-a"),
    venue_b: str = typer.Option("hyperliquid", "--venue-b"),
    base: str = typer.Option("BTC", "--base"),
    symbol_a: str | None = typer.Option(None, "--symbol-a"),
    symbol_b: str | None = typer.Option(None, "--symbol-b"),
    quantity: float = typer.Option(0.001, "--quantity"),
    direction: str = typer.Option("buy_a_sell_b", "--direction"),
    max_notional_usd: float = typer.Option(25.0, "--max-notional-usd"),
    confirmation: str = typer.Option("", "--confirm", help="Must be TESTNET_CANARY"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Run one explicitly confirmed testnet hedge and immediately close it."""
    from src.arbitrage.spread.canary import CONFIRMATION_TOKEN, CanaryRequest, TestnetCanary
    from src.cli.bootstrap import _close_resources, build_orchestrator, build_store
    from src.exchange.factory import ExchangeFactory

    if confirmation != CONFIRMATION_TOKEN:
        console.print(f"[red]Refusing canary: pass --confirm {CONFIRMATION_TOKEN}[/red]")
        raise typer.Exit(EXIT_REJECTED)

    async def _run() -> tuple[Any, dict[str, Any]]:
        selected_names = (venue_a.lower(), venue_b.lower())
        selected, secrets = load_exchange_configuration(target_network=NetworkType.TESTNET, venues=selected_names)
        exchanges = await ExchangeFactory.initialize_exchanges(selected, secrets, fail_fast=True)
        store = None
        try:
            store = await build_store()
            for name, exchange in exchanges.items():
                exchange.execution_account_id = str(selected[name].get("account_id", "default"))
        except BaseException:
            await _close_resources(exchanges, store)
            raise
        # The builder owns the supplied resources, including cleanup if it fails.
        orch = await build_orchestrator(_exchanges=exchanges, _store=store, use_websocket=False)
        try:
            result = await TestnetCanary(exchanges, store, orchestrator=orch).run(
                CanaryRequest(
                    base=base,
                    venue_a=selected_names[0],
                    venue_b=selected_names[1],
                    quantity_base=quantity,
                    direction=direction,
                    symbol_a=symbol_a,
                    symbol_b=symbol_b,
                    max_notional_usd=max_notional_usd,
                    confirmation=confirmation,
                )
            )
            return result, {"venues": selected_names, "network": "testnet"}
        finally:
            await _close_resources({}, store=orch)

    try:
        result, context = asyncio.run(_run())
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        console.print(f"[red]Testnet canary failed before submission: {exc}[/red]")
        raise typer.Exit(EXIT_GENERAL_ERROR) from exc
    payload = {
        **context,
        "status": result.status,
        "direction": result.direction,
        "venue_a": result.venue_a,
        "venue_b": result.venue_b,
        "symbol_a": result.symbol_a,
        "symbol_b": result.symbol_b,
        "quantity_base": result.quantity_base,
        "buy_price": result.buy_price,
        "sell_price": result.sell_price,
        "error": result.error,
        "opening_cycle_id": result.opening.cycle.cycle_id if result.opening else None,
        "closing_status": result.closing.status if result.closing else None,
    }
    if json_output:
        typer.echo(json.dumps(payload, indent=2, default=str))
    else:
        console.print(payload)
    if result.status == "CLOSED":
        return
    raise typer.Exit(EXIT_NEEDS_MANUAL if result.status == "RECOVERY" else EXIT_GENERAL_ERROR)


@funding_app.command(name="run")
def arb_run(
    min_spread: float = typer.Option(0.01, "--min-spread", help="Minimum abs funding rate spread to open"),
    exit_spread: float = typer.Option(0.001, "--exit-spread", help="Spread below which to close position"),
    notional: float = typer.Option(1000.0, "--notional", help="USD notional per leg"),
    interval: int = typer.Option(60, "--interval", help="Seconds between scans"),
    max_positions: int = typer.Option(5, "--max-positions", help="Max concurrent hedged positions"),
    base: str | None = typer.Option(None, "--base", help="Comma-separated base assets, e.g. BTC,ETH"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Scan and log without executing orders"),
) -> None:
    """Continuously scan, auto-open hedged positions, and auto-close when spreads narrow.

    Press Ctrl+C to stop gracefully.
    """
    from src.arbitrage.funding.runner import ArbConfig, AutoArbRunner
    from src.cli.bootstrap import _close_resources, build_arb_scanner, build_orchestrator

    async def _run() -> None:
        _exchanges, registry, store, cache, pair_matcher, comparator = await build_arb_scanner()

        from src.arbitrage.funding.monitor import FundingRateMonitor
        from src.arbitrage.funding.position_manager import HedgedPositionManager

        try:
            position_manager = HedgedPositionManager(store)
            monitor = FundingRateMonitor(
                registry,
                cache,
                pair_matcher,
                comparator,
                position_manager,
                store,
            )
        except BaseException:
            await _close_resources(_exchanges, store, cache)
            raise

        # Build orchestrator once and reuse for all orders
        try:
            orch = await build_orchestrator(
                _exchanges=_exchanges,
                _store=store,
                use_websocket=False,  # polling mode for daemon
            )
        except BaseException:
            # The builder closes the exchanges and store; the funding cache is ours.
            await _close_resources({}, cache=cache)
            raise

        async def _submit(intent) -> dict:
            return await orch.submit(intent)

        try:
            config = ArbConfig(
                min_spread_pct=min_spread,
                exit_spread_pct=exit_spread,
                notional_per_leg=notional,
                max_positions=max_positions,
                interval_seconds=interval,
                dry_run=dry_run,
            )
            base_list = [b.strip() for b in base.split(",")] if base else None

            runner = AutoArbRunner(
                monitor,
                position_manager,
                _submit,
                config,
                base_filter=base_list,
                quote_fetcher=orch.quote_fetcher,
                get_position=orch.get_position,
            )
            await runner.run()
        except asyncio.CancelledError:
            pass
        finally:
            await _close_resources({}, store=orch, cache=cache)

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        console.print("\n[dim]AutoArb daemon stopped.[/dim]")


@funding_app.command(name="positions")
def arb_positions(
    json_output: bool = typer.Option(False, "--json", help="Machine-readable JSON output"),
) -> None:
    """List open hedged funding-rate arbitrage positions."""
    from src.arbitrage.funding.position_manager import HedgedPositionManager

    async def _list() -> list:
        from src.cli.bootstrap import _close_resources, build_store

        store = await build_store()
        try:
            pm = HedgedPositionManager(store)
            return await pm.get_open_positions()
        finally:
            await _close_resources({}, store=store)

    positions = asyncio.run(_list())

    if json_output:
        data = [
            {
                "position_id": p.position_id,
                "base": p.pair.base,
                "venue_long": p.pair.venue_a,
                "venue_short": p.pair.venue_b,
                "notional_per_leg": p.notional_per_leg,
                "rate_at_open_a": p.rate_at_open_a,
                "rate_at_open_b": p.rate_at_open_b,
                "intent_open": p.intent_open,
                "status": p.status,
            }
            for p in positions
        ]
        typer.echo(json.dumps(data, indent=2, default=str))
        raise typer.Exit(0)

    if not positions:
        console.print("[dim]No open hedged positions.[/dim]")
        raise typer.Exit(0)

    table = Table(title="Open Hedged Positions")
    table.add_column("ID", style="bold")
    table.add_column("Base")
    table.add_column("Long", style="green")
    table.add_column("Short", style="red")
    table.add_column("Notional", justify="right")
    table.add_column("Rate A (open)", justify="right")
    table.add_column("Rate B (open)", justify="right")
    table.add_column("Status")

    for p in positions:
        table.add_row(
            p.position_id,
            p.pair.base,
            p.pair.venue_a,
            p.pair.venue_b,
            f"${p.notional_per_leg:,.0f}",
            f"{p.rate_at_open_a * 100:.4f}%" if p.rate_at_open_a else "—",
            f"{p.rate_at_open_b * 100:.4f}%" if p.rate_at_open_b else "—",
            p.status,
        )

    console.print(table)
    console.print(f"\n[dim]{len(positions)} open position(s).[/dim]")


@funding_app.command(name="history")
def arb_history(
    base: str = typer.Argument(..., help="Base asset, e.g. BTC"),
    venue: str = typer.Option("hyperliquid", "--venue", help="Venue to query history for"),
    limit: int = typer.Option(100, "--limit", help="Max rows to return"),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable JSON output"),
) -> None:
    """View funding rate history for a base asset on a venue."""

    async def _history() -> list[dict]:
        from src.cli.bootstrap import _close_resources, build_store
        from src.market.registry import InstrumentRegistry, instrument_from_row

        store = await build_store()
        try:
            registry = InstrumentRegistry()
            try:
                rows = await store.load_instruments_by_query()
                for row in rows:
                    registry.add(instrument_from_row(row))
            except Exception:
                pass

            # Find the instrument symbol for this base + venue + perp
            inst = registry.find_one(
                base=base,
                venue=venue,
                market_type="perp",
                quote_preference=["USDT", "USDC", "USD"],
            )
            symbol = inst.venue_symbol if inst else f"{base}/USDT:USDT"
            return await store.get_funding_history(venue=venue, symbol=symbol, limit=limit)
        finally:
            await _close_resources({}, store=store)

    rows = asyncio.run(_history())

    if json_output:
        typer.echo(json.dumps(rows, indent=2, default=str))
        raise typer.Exit(0)

    if not rows:
        console.print(f"[yellow]No funding rate history for {base} on {venue}.[/yellow]")
        console.print("[dim]Run 'omnitrade-arb funding scan' first to populate data.[/dim]")
        raise typer.Exit(1)

    table = Table(title=f"Funding Rate History — {base} on {venue}")
    table.add_column("Time", style="dim")
    table.add_column("Funding Rate", justify="right")
    table.add_column("Mark Price", justify="right")
    table.add_column("Next Funding", justify="right")

    for r in rows:
        fr_str = f"{r['funding_rate'] * 100:.4f}%" if r.get("funding_rate") else "—"
        mp_str = f"${r['mark_price']:,.2f}" if r.get("mark_price") else "—"
        nft = r.get("next_funding_time")
        nft_str = f"{nft:.0f}" if nft else "—"
        table.add_row(r.get("fetched_at", "")[:19], fr_str, mp_str, nft_str)

    console.print(table)
    console.print(f"\n[dim]{len(rows)} row(s).[/dim]")


def _signal_style(signal: str) -> str:
    if signal == "none":
        return f"[dim]{signal}[/dim]"
    if "open" in signal:
        return f"[green]{signal}[/green]"
    return signal
