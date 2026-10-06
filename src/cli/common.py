"""Shared runtime options and terminal conventions for the four applications."""

import logging
from pathlib import Path

import typer
from click.core import ParameterSource
from rich.console import Console


def _global_options(
    ctx: typer.Context,
    config: Path | None = typer.Option(None, "--config", envvar="OMNITRADE_CONFIG", help="Shared runtime profile"),
    log_json: bool = typer.Option(False, "--log-json", help="Emit structured JSON log lines to stderr"),
) -> None:
    """Global options applied before every command."""
    from src.cli.runtime import configure_runtime
    from src.observability.logging import setup_logging

    explicit_config = ctx.get_parameter_source("config") == ParameterSource.COMMANDLINE
    if ctx.parent is None or explicit_config:
        try:
            configure_runtime(config)
        except (OSError, TypeError, ValueError) as exc:
            raise typer.BadParameter(str(exc), param_hint="--config") from exc

    # Always configure logging so the default human-readable output carries a
    # timestamp; previously only --log-json wired a formatter, leaving plain
    # terminal logs timestamp-free.
    if ctx.parent is None or ctx.get_parameter_source("log_json") == ParameterSource.COMMANDLINE:
        setup_logging(level=logging.DEBUG, json_mode=log_json, logger_names=["src"])


console = Console()

# Exit codes. See docs/user-guide/cli/index.md ("Exit codes")
EXIT_ALL_FILLED = 0
EXIT_GENERAL_ERROR = 1
EXIT_REJECTED = 2
EXIT_ROLLED_BACK = 3
EXIT_NEEDS_MANUAL = 4
