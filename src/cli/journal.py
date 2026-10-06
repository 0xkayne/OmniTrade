"""Independent Omnitrade application entrypoint."""

from __future__ import annotations

import asyncio

import typer
from rich.table import Table

from src.cli.common import EXIT_REJECTED, _global_options, console

# ── trades command group ────────────────────────────────────────────

app = typer.Typer(name="omnitrade-journal", help="Manual trade journal.", no_args_is_help=True)
app.callback()(_global_options)


@app.command(name="record")
def trades_record(
    symbol: str = typer.Option(..., "--symbol", prompt="Symbol"),
    side: str = typer.Option(..., "--side", prompt="Side (buy/sell)"),
    qty: float = typer.Option(..., "--qty", prompt="Qty"),
    price: float = typer.Option(..., "--price", prompt="Price"),
    venue: str | None = typer.Option(None, "--venue", help="Venue (e.g. hyperliquid/binance)"),
    tag: str | None = typer.Option(None, "--tag", help="Category label"),
    fee: float | None = typer.Option(None, "--fee", help="Fee in USD"),
    pnl: float | None = typer.Option(None, "--pnl", help="Known PnL in USD (if closed)"),
    strategy: str | None = typer.Option(None, "--strategy", help="Strategy / signal label"),
    reason: str | None = typer.Option(None, "--reason", help="Decision rationale"),
    note: str | None = typer.Option(None, "--note", help="Free-form note"),
    ts: str | None = typer.Option(None, "--ts", help="ISO timestamp (default: now)"),
) -> None:
    """Record one manual trade (a single order) in the trade log."""
    from src.cli.bootstrap import build_store
    from src.trade_log.service import TradeLogService

    side_l = side.strip().lower()
    if side_l not in ("buy", "sell"):
        console.print("[red]side must be 'buy' or 'sell'.[/red]")
        raise typer.Exit(EXIT_REJECTED)

    async def _record() -> dict:
        store = await build_store()
        try:
            record = await TradeLogService(store).record(
                symbol=symbol.strip().upper(),
                side=side_l,
                qty=qty,
                price=price,
                venue=venue,
                tag=tag,
                fee_usd=fee,
                pnl_usd=pnl,
                strategy=strategy,
                reason=reason,
                note=note,
                ts=ts,
            )
            return record.to_dict()
        finally:
            await store.close()

    try:
        rec = asyncio.run(_record())
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(EXIT_REJECTED) from exc
    console.print(
        f"[green]Recorded[/green] {rec['side']} {rec['qty']:g} {rec['symbol']} @ {rec['price']:g} "
        f"(id {rec['id']}, ~${rec['notional_usd']:,.2f})"
    )


@app.command(name="list")
def trades_list(
    tag: str | None = typer.Option(None, "--tag", help="Filter by tag"),
    limit: int = typer.Option(200, "--limit", min=1, help="Max rows"),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable JSON output"),
) -> None:
    """List recorded trades, newest first."""
    import json as _json

    from src.cli.bootstrap import build_store

    async def _list() -> list:
        store = await build_store()
        try:
            from src.trade_log.service import TradeLogService

            return await TradeLogService(store).list(tag=tag, limit=limit)
        finally:
            await store.close()

    rows = asyncio.run(_list())
    if json_output:
        console.print_json(_json.dumps(rows, ensure_ascii=False))
        raise typer.Exit(0)

    table = Table(title=f"Trade Log ({len(rows)} row(s))")
    for col in ("ts", "symbol", "tag", "side", "qty", "price", "notional", "pnl", "strategy"):
        table.add_column(col)
    for r in rows:
        table.add_row(
            (r.get("ts") or "")[:19],
            str(r.get("symbol") or ""),
            str(r.get("tag") or ""),
            str(r.get("side") or ""),
            f"{r.get('qty') or 0:g}",
            f"{r.get('price') or 0:g}",
            f"{r.get('notional_usd') or 0:,.2f}",
            f"{r.get('pnl_usd')}" if r.get("pnl_usd") is not None else "—",
            str(r.get("strategy") or ""),
        )
    console.print(table)


@app.command(name="export")
def trades_export(
    fmt: str = typer.Option("csv", "--format", help="csv or json"),
    out: str | None = typer.Option(None, "--out", help="Output file (default: stdout)"),
    tag: str | None = typer.Option(None, "--tag", help="Filter by tag"),
) -> None:
    """Export recorded trades to CSV or JSON."""
    from pathlib import Path as _Path

    from src.cli.bootstrap import build_store
    from src.trade_log.service import TradeLogService

    if fmt.lower() not in ("csv", "json"):
        raise typer.BadParameter("format must be csv or json", param_hint="--format")

    async def _all() -> tuple[str, int]:
        store = await build_store()
        try:
            return await TradeLogService(store).export(fmt=fmt.lower(), tag=tag)
        finally:
            await store.close()

    data, count = asyncio.run(_all())
    if out:
        _Path(out).write_text(data, encoding="utf-8")
        console.print(f"Exported {count} trade(s) to {out}")
    else:
        typer.echo(data, nl=False)
