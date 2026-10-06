"""Quantitative execution, backtesting and the oneFill feature."""

from __future__ import annotations

import asyncio
from pathlib import Path

import typer

from src.cli.backtest import app as backtest_app
from src.cli.common import _global_options, console
from src.cli.main import app as onefill_app

app = typer.Typer(name="omnitrade-quant", help="Strategy execution, backtesting and oneFill.", no_args_is_help=True)
app.callback()(_global_options)
app.add_typer(onefill_app, name="onefill")
app.add_typer(backtest_app, name="backtest")


@app.command(name="run")
def quant_run(
    strategy_config: Path = typer.Option(..., "--strategy-config", help="Explicit task and instrument configuration"),
    network: str = typer.Option("testnet", "--network", help="testnet or explicitly selected mainnet"),
    execute: bool = typer.Option(False, "--execute", help="Enable real order submission; default is preview"),
    once: bool = typer.Option(False, "--once", help="Process one completed-candle tick and exit"),
) -> None:
    """Run an execution-driven spot strategy; previews have isolated state."""
    from src.cli.bootstrap import build_strategy_runner
    from src.cli.config import read_yaml_mapping
    from src.market.instrument import NetworkType

    try:
        target_network = NetworkType(network)
        settings = read_yaml_mapping(strategy_config)
    except (ValueError, OSError) as exc:
        raise typer.BadParameter(str(exc)) from exc

    async def _run():
        runner, resource = await build_strategy_runner(settings, target_network=target_network, execute=execute)
        try:
            if once:
                return await runner.tick()
            await runner.run()
            return None
        finally:
            await resource.close()

    try:
        results = asyncio.run(_run())
    except KeyboardInterrupt:
        console.print("Strategy stopped.")
        return
    except (ValueError, RuntimeError) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    if results is not None:
        console.print_json(data=results)
