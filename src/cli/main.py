"""Omnitrade oneFill CLI subgroup — multi-venue coordinated order execution."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import uuid
from dataclasses import replace
from math import isfinite
from typing import Any, NamedTuple

import typer
import yaml
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from src.cli.common import (
    EXIT_ALL_FILLED,
    EXIT_GENERAL_ERROR,
    EXIT_NEEDS_MANUAL,
    EXIT_REJECTED,
    EXIT_ROLLED_BACK,
    _global_options,
    console,
)
from src.cli.config import load_exchange_configuration
from src.coordinator.intent import _EMPTY_LEG_CONFIG, Intent, LegConfig
from src.coordinator.state_machine import BLOCKING_STATE
from src.market.instrument import NetworkType

app = typer.Typer(
    name="onefill",
    help="Multi-venue coordinated order execution.",
    no_args_is_help=True,
)


app.callback()(_global_options)
logger = logging.getLogger(__name__)

_STATUS_TO_EXIT: dict[str, int] = {
    "ALL_FILLED": EXIT_ALL_FILLED,
    "REJECTED": EXIT_REJECTED,
    "ROLLED_BACK": EXIT_ROLLED_BACK,
    "ROLLED_BACK_FAILED": EXIT_NEEDS_MANUAL,
    "DRY_RUN": EXIT_ALL_FILLED,
    "RESIDUAL_DUST": EXIT_ALL_FILLED,
    "NEEDS_MANUAL": EXIT_NEEDS_MANUAL,
}


# ---------------------------------------------------------------------------
# Parse helpers
# ---------------------------------------------------------------------------


class SplitResult(NamedTuple):
    ratios: dict[str, float]
    leg_configs: dict[str, LegConfig]


def parse_split(raw: str) -> SplitResult:
    """Parse split string into ratios and per-leg overrides.

    Format: venue=ratio[:side[:product[:leverage]]]
    Examples:
      "binance=0.5,hyperliquid=0.5"             — no overrides
      "binance=0.5,hyperliquid=0.5:sell"        — HL leg overrides side
      "binance=0.5,hyperliquid=0.5:sell:perp:3" — HL leg overrides side, product, leverage
    """
    ratios: dict[str, float] = {}
    leg_configs: dict[str, LegConfig] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise typer.BadParameter(f"Invalid split format: '{part}'. Expected venue=ratio")
        venue, rest = part.split("=", 1)
        venue = venue.strip()
        rest = rest.strip()
        if not venue or venue in ratios:
            raise typer.BadParameter(f"Venue must be nonempty and unique: {venue!r}")

        # Split on ':' to separate ratio from optional override fields
        fields = rest.split(":")
        if len(fields) > 4:
            raise typer.BadParameter(f"Too many split fields for {venue}")
        ratio_str = fields[0].strip()
        try:
            ratio = float(ratio_str)
        except ValueError as err:
            if "(" in ratio_str:
                raise typer.BadParameter(
                    f"Invalid ratio value: '{ratio_str}'. "
                    "Parenthesized overrides are not supported — "
                    "use colon syntax: venue=ratio:side:product:leverage "
                    "(e.g. binance=0.5:buy:spot)."
                ) from err
            raise typer.BadParameter(f"Invalid ratio value: '{ratio_str}'") from err
        if not isfinite(ratio) or ratio <= 0:
            raise typer.BadParameter(f"Ratio must be positive, got {ratio}")
        ratios[venue] = ratio

        if len(fields) > 1:
            leg_side = fields[1].strip() if len(fields) > 1 and fields[1].strip() else None
            leg_product = fields[2].strip() if len(fields) > 2 and fields[2].strip() else None
            leg_leverage_str = fields[3].strip() if len(fields) > 3 and fields[3].strip() else None
            leg_leverage = None
            if leg_leverage_str:
                try:
                    leg_leverage = int(leg_leverage_str)
                except ValueError as err:
                    raise typer.BadParameter(f"Invalid leverage value for {venue}: '{leg_leverage_str}'") from err
            try:
                leg_configs[venue] = LegConfig(product=leg_product, side=leg_side, leverage=leg_leverage)
            except ValueError as e:
                raise typer.BadParameter(f"Invalid leg config for {venue}: {e}") from e

    return SplitResult(ratios=ratios, leg_configs=leg_configs)


def parse_quote_preference(raw: str) -> list[str]:
    """Parse 'USDT,USDC' into ['USDT', 'USDC']."""
    return [q.strip() for q in raw.split(",") if q.strip()]


def _apply_leg_overrides(values: list[str], field: str, split: dict[str, float], configs: dict[str, LegConfig]) -> None:
    seen: set[str] = set()
    for value in values:
        venue, separator, setting = value.partition("=")
        venue, setting = venue.strip(), setting.strip()
        if not separator or not setting or venue not in split or venue in seen:
            raise typer.BadParameter(f"{field}: expected one venue=value per selected venue, got {value!r}")
        seen.add(venue)
        configs[venue] = replace(configs.get(venue, _EMPTY_LEG_CONFIG), **{field: setting})


def _precheck_instruments(
    base: str,
    product: str,
    split_dict: dict[str, float],
    leg_configs: dict[str, LegConfig],
    *,
    network: NetworkType | None = None,
    contract_type: str | None = None,
    settlement_asset: str | None = None,
) -> None:
    """Check the instrument cache for each venue in the split.

    Fails fast if any venue is missing the requested pair, before the
    orchestrator is bootstrapped. Best-effort — cache failures are logged
    and the order proceeds normally.
    """

    from src.cli.runtime import get_database_path

    try:
        db_path = get_database_path()
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(EXIT_GENERAL_ERROR) from exc
    if not db_path.exists():
        return

    async def _check():
        from src.cli.bootstrap import build_store

        store = await build_store()
        try:
            cache_age = await store.instrument_cache_age()
            if cache_age is None:
                return

            for venue in split_dict:
                lc = leg_configs.get(venue, _EMPTY_LEG_CONFIG)
                leg_product = lc.resolve_product(product)
                rows = await store.load_instruments_by_query(
                    base=base,
                    venue=venue,
                    market_type=leg_product,
                )
                expected_contract = lc.contract_type or contract_type or ("linear" if leg_product == "perp" else None)
                expected_settlement = lc.settlement_asset or settlement_asset
                rows = [
                    row
                    for row in rows
                    if (network is None or row.network == network.value)
                    and (leg_product == "spot" or bool(row.is_inverse) == (expected_contract == "inverse"))
                    and (expected_settlement is None or getattr(row, "settlement_asset", None) == expected_settlement)
                ]
                if not rows:
                    # Best-effort cache pre-check: a missing venue in the cache may just
                    # mean that venue wasn't loaded (e.g. no API key configured), so don't
                    # hard-fail here — the Validator in the orchestrator is the real gate.
                    print(
                        f"Pre-check skip: {base} {leg_product} not in cache for {venue} "
                        f"— proceeding (Validate will confirm availability).",
                        file=sys.stderr,
                    )
                    continue
        finally:
            await store.close()

    try:
        asyncio.run(_check())
    except typer.Exit:
        raise
    except Exception:
        logger.warning("Instrument cache pre-check failed, proceeding anyway", exc_info=True)


# ---------------------------------------------------------------------------
# JSON output helper
# ---------------------------------------------------------------------------


def _derive_leg_notional(leg: dict[str, Any]) -> float:
    notional = leg.get("notional_usd") or leg.get("planned_notional_usd") or 0.0
    if notional == 0.0:
        fill_qty = leg.get("filled_amount", 0.0)
        fill_price = leg.get("avg_price")
        if fill_qty and fill_price:
            notional = fill_qty * fill_price
    return notional


def _map_leg_for_json(
    leg: dict[str, Any], default_product: str, default_side: str, *, dry_run: bool = False
) -> dict[str, Any]:
    """Normalise a single leg dict into the standard JSON leg schema."""
    filled = 0.0 if dry_run else leg.get("filled_amount")
    if not dry_run and "filled_qty_native" in leg and leg["filled_qty_native"] is None:
        filled = None
    price = leg.get("avg_price")
    notional = (
        _derive_leg_notional(leg)
        if dry_run
        else (0.0 if filled == 0 else filled * price if filled is not None and price is not None else None)
    )

    market_type = leg.get("market_type", default_product)
    side = leg.get("side", default_side)

    entry: dict[str, Any] = {
        "venue": leg.get("venue", ""),
        "instrument": leg.get("instrument", leg.get("instrument_venue_symbol", "")),
        "market_type": market_type,
        "side": side,
        "leverage": leg.get("leverage", 1),
        "notional_usd": notional,
        "qty_base": leg.get("planned_qty_base") if dry_run else filled,
        "order_id": leg.get("order_id"),
        "filled_amount": filled,
        "avg_price": leg.get("avg_price"),
        "fee_usd": leg.get("estimated_fee_usd") if dry_run else leg.get("fee"),
        "slippage_pct": leg.get("estimated_slippage_pct"),
    }
    for field in (
        "leg_id",
        "status",
        "error",
        "client_order_id",
        "planned_qty_base",
        "owned_qty_native",
        "dust_qty_native",
        "contract_type",
        "settlement_asset",
        "contract_size",
        "is_inverse",
        "quantity_unit",
        "planned_qty_native",
        "filled_qty_native",
        "position_effect",
        "close_all",
        "network",
        "remaining_requested_qty_native",
        "position_before_qty_native",
        "position_after_qty_native",
        "has_complete_fees",
    ):
        if field in leg:
            entry[field] = leg[field]
    return entry


def _to_json_output(result: dict[str, Any], intent: Intent) -> dict[str, Any]:
    """Transform an orchestrator result dict into the standard JSON output schema."""
    status = result.get("status", "UNKNOWN")

    # Map legs from wherever they come from
    raw_legs = result.get("plan", {}).get("legs", []) if status == "DRY_RUN" else result.get("legs", [])

    legs = [_map_leg_for_json(leg, intent.product, intent.side, dry_run=status == "DRY_RUN") for leg in raw_legs]

    # Compute aggregate
    total_notional = intent.total_notional_usd
    fee_values = [leg.get("fee_usd", 0.0) for leg in legs]
    total_fee_usd = None if any(value is None for value in fee_values) else sum(fee_values)
    if status == "DRY_RUN":
        total_fee_usd = result.get("plan", {}).get("aggregate", {}).get("estimated_fee_usd", 0.0)
        weighted_avg_price = result.get("plan", {}).get("aggregate", {}).get("estimated_avg_price", None)
    else:
        complete = all(
            leg["filled_amount"] is not None and (leg["filled_amount"] == 0 or leg["avg_price"] is not None)
            for leg in legs
        )
        total_filled = sum(leg["filled_amount"] or 0 for leg in legs)
        weighted_avg_price = (
            sum(leg["avg_price"] * leg["filled_amount"] for leg in legs if leg["filled_amount"]) / total_filled
            if complete and total_filled > 0
            else None
        )

    duration_ms = None
    if result.get("execution_time_s") is not None:
        duration_ms = round(result["execution_time_s"] * 1000)

    error = result.get("reason") or result.get("error") or None

    output = {
        "intent_id": result.get("intent_id", intent.intent_id),
        "status": status,
        "legs": legs,
        "aggregate": {
            "total_notional": total_notional,
            "weighted_avg_price": weighted_avg_price,
            "total_fee_usd": total_fee_usd,
            "duration_ms": duration_ms,
        },
        "error": error,
    }

    for field in (
        "schema_version",
        "owner",
        "task_id",
        "run_id",
        "completed_at",
        "is_duplicate",
        "residual_exposure_usd",
    ):
        if field in result:
            output[field] = result[field]

    if result.get("validation_failures"):
        output["validation_failures"] = result["validation_failures"]
    if result.get("risk_failures"):
        output["risk_failures"] = result["risk_failures"]
    rejected = result.get("rejected_venues") or result.get("plan", {}).get("rejected_venues")
    if rejected:
        output["rejected_venues"] = rejected

    if result.get("timing"):
        output["timing"] = result["timing"]

    return output


# ---------------------------------------------------------------------------
# Rich rendering helpers
# ---------------------------------------------------------------------------

_STATUS_COLORS: dict[str, str] = {
    "ALL_FILLED": "green",
    "REJECTED": "red",
    "ROLLED_BACK": "yellow",
    "ROLLED_BACK_FAILED": "red",
    "RESOLVED_MANUAL": "blue",
    "DRY_RUN": "cyan",
    "NEEDS_MANUAL": "red",
    "PARTIAL_FILLED": "yellow",
}


def _make_table(title: str) -> Table:
    return Table(title=title, show_header=True, header_style="bold")


def _format_leverage(market_type: str, leverage: int) -> str:
    """Display leverage only for perp legs above 1x."""
    return f"{leverage}x" if market_type == "perp" and leverage > 1 else "—"


def _render_order_result(result: dict[str, Any], intent: Intent) -> None:
    """Render an order result with rich."""
    status = result.get("status", "UNKNOWN")
    color = _STATUS_COLORS.get(status, "white")

    # Build header panel
    header_text = Text()
    header_text.append("Status:  ", style="bold")
    header_text.append(status, style=f"bold {color}")

    # Extract legs and rejected venues once (source depends on dry-run vs execution)
    if status == "DRY_RUN":
        raw_legs = result.get("plan", {}).get("legs", [])
        rejected = result.get("plan", {}).get("rejected_venues", [])
    else:
        raw_legs = result.get("legs", [])
        rejected = result.get("rejected_venues", [])

    sides = {leg.get("side", intent.side) for leg in raw_legs}
    products = {leg.get("market_type", intent.product) for leg in raw_legs}

    amount_label = "all position" if intent.close_all else f"${intent.total_notional_usd or 0:,.2f}"
    if len(sides) == 1 and len(products) == 1:
        summary = f"{intent.position_effect} {intent.side} {amount_label} {intent.base} ({intent.product})"
    else:
        side_str = "/".join(sorted(sides)) if sides else intent.side
        product_str = "/".join(sorted(products)) if products else intent.product
        summary = f"{intent.position_effect} {amount_label} {intent.base} (sides: {side_str}, products: {product_str})"
    header_text.append(f"\nIntent:  {summary} across {len(intent.split)} venues")
    if "intent_id" in result:
        header_text.append(f"\nID:      {result['intent_id']}")

    reason = result.get("reason")
    if reason:
        header_text.append(f"\nReason:  {reason}", style="dim")

    panel = Panel(header_text, title="Omnitrade — Order Result", border_style=color)
    console.print(panel)

    # Legs table
    if raw_legs:
        table = Table(title="Leg Details", show_header=True, header_style="bold")
        table.add_column("Venue", style="cyan")
        table.add_column("Instrument")
        table.add_column("Side")
        table.add_column("Lev")
        table.add_column("Notional")
        table.add_column("Base qty")
        table.add_column("Planned native" if status == "DRY_RUN" else "Filled native")
        table.add_column("Contract / settle")
        table.add_column("Avg Price", justify="right")
        table.add_column("Slippage", justify="right")
        table.add_column("Fee", justify="right")
        table.add_column("Status")

        for leg in raw_legs:
            instrument_str = leg.get("instrument", leg.get("instrument_venue_symbol", ""))
            mapped = _map_leg_for_json(leg, intent.product, intent.side, dry_run=status == "DRY_RUN")
            notional = mapped["notional_usd"]
            qty = mapped["qty_base"]
            native_qty = leg.get("planned_qty_native" if status == "DRY_RUN" else "filled_qty_native")
            avg_price = leg.get("estimated_avg_price") if status == "DRY_RUN" else leg.get("avg_price")
            slippage = leg.get("estimated_slippage_pct", "—")
            fee = mapped["fee_usd"]
            leg_status = leg.get("status", "—")
            leg_side = leg.get("side", intent.side)
            leg_leverage = leg.get("leverage", 1)
            leg_market_type = leg.get("market_type", intent.product)

            table.add_row(
                leg.get("venue", ""),
                str(instrument_str),
                leg_side,
                _format_leverage(leg_market_type, leg_leverage),
                f"${notional:,.2f}" if isinstance(notional, (int, float)) else "—",
                f"{qty:.6f}" if isinstance(qty, (int, float)) else "—",
                str(native_qty) if native_qty is not None else "—",
                f"{leg.get('contract_type') or 'spot'} / {leg.get('settlement_asset') or '—'}",
                f"${avg_price:,.2f}" if isinstance(avg_price, (int, float)) else "—",
                f"{slippage}%" if isinstance(slippage, (int, float)) else str(slippage),
                f"${fee:,.2f}" if isinstance(fee, (int, float)) else "—",
                leg_status,
            )
        console.print(table)

        leg_errors = [(leg.get("venue", "?"), leg["error"]) for leg in raw_legs if leg.get("error")]
        if leg_errors:
            console.print("\n[bold]Leg errors:[/bold]")
            for venue, err in leg_errors:
                console.print(f"  • {venue}: {err}")

    if rejected:
        formatted = ", ".join(f"{item.get('venue', '?')} ({item.get('reason', '?')})" for item in rejected)
        console.print(f"\n[dim]Rejected venues: {formatted}[/dim]")

    validation_failures = result.get("validation_failures") or []
    if validation_failures:
        console.print("\n[bold]Validation failures:[/bold]")
        for item in validation_failures:
            console.print(f"  • {item.get('venue', '?')}: {item.get('reason', '?')}")

    # Aggregate summary
    if status == "DRY_RUN":
        agg = result.get("plan", {}).get("aggregate", {})
        if agg:
            console.print(
                f"\nEstimated avg price: ${agg.get('estimated_avg_price', '—'):,.2f}"
                if isinstance(agg.get("estimated_avg_price"), (int, float))
                else ""
            )
            console.print(
                f"Estimated total fee: ${agg.get('estimated_fee_usd', '—'):,.2f}"
                if isinstance(agg.get("estimated_fee_usd"), (int, float))
                else ""
            )
    elif status == "ALL_FILLED":
        exec_time = result.get("execution_time_s", 0)
        console.print(f"\nDuration: {exec_time * 1000:.0f}ms")

    # Reconciliation info
    reconciliation = result.get("reconciliation")
    if reconciliation:
        rec_status = reconciliation.get("status", "—")
        residual = reconciliation.get("residual_exposure_usd", 0)
        console.print(f"\n[yellow]Reconciliation: {rec_status}[/yellow]")
        if residual is None:
            console.print("[red]Residual exposure is unknown; venue order reconciliation is required.[/red]")
        elif residual:
            console.print(f"[yellow]Residual exposure: ${residual:,.2f}[/yellow]")

    # Timing breakdown
    timing = result.get("timing")
    if timing:
        _render_timing(timing)


def _render_timing(timing: dict[str, Any]) -> None:
    """Render a timing breakdown table."""
    table = _make_table("Timing Breakdown")
    table.add_column("Phase", style="cyan")
    table.add_column("Duration (ms)", justify="right")
    table.add_column("Per-leg detail")

    bootstrap_ms = timing.get("bootstrap_ms", 0)
    if bootstrap_ms:
        table.add_row("bootstrap", f"{bootstrap_ms:.1f}", "build_orchestrator()")

    phases = timing.get("phases", {})
    for phase_name in ("plan", "validate", "execute", "reconcile"):
        phase = phases.get(phase_name)
        if phase is None or phase.get("total_ms", 0) == 0:
            continue
        total = phase["total_ms"]
        legs = phase.get("legs", {})
        detail_parts = []
        for venue, leg_data in sorted(legs.items()):
            parts = []
            for k, v in sorted(leg_data.items()):
                if k == "poll_attempts":
                    parts.append(f"{k}={int(v)}")
                else:
                    parts.append(f"{k}={v:.0f}ms")
            detail_parts.append(f"{venue}: {', '.join(parts)}")
        detail = " | ".join(detail_parts) if detail_parts else "—"
        table.add_row(phase_name, f"{total:.1f}", detail)

    total_ms = timing.get("total_ms", 0)
    table.add_row("[bold]Total[/bold]", f"[bold]{total_ms:.1f}[/bold]", "")
    console.print(table)


def _render_query_result(intent_row: Any, leg_rows: list[Any]) -> None:
    """Render a query result with rich."""
    header = Text()
    header.append(f"Intent:  {intent_row.intent_id}", style="bold")
    header.append(f"\nStatus:  {intent_row.status}", style=f"bold {_STATUS_COLORS.get(intent_row.status, 'white')}")
    header.append(f"\nCreated: {intent_row.created_at}")
    header.append(f"\nUpdated: {intent_row.updated_at}")

    # Parse raw intent JSON for details
    try:
        raw = json.loads(intent_row.raw_intent_json)
        header.append(
            f"\nSide:    {raw.get('side', '?')} ${(raw.get('total_notional_usd') or 0):,.2f} "
            f"{raw.get('base', '?')} ({raw.get('product', '?')})"
        )
    except (json.JSONDecodeError, TypeError):
        pass

    panel = Panel(header, title="Omnitrade — Intent Query", border_style="blue")
    console.print(panel)

    if leg_rows:
        table = Table(title="Legs", show_header=True, header_style="bold")
        table.add_column("Leg ID")
        table.add_column("Venue", style="cyan")
        table.add_column("Instrument")
        table.add_column("Order ID")
        table.add_column("Lev")
        table.add_column("Status")
        table.add_column("Filled base", justify="right")
        table.add_column("Filled native", justify="right")
        table.add_column("Unit")
        table.add_column("Avg Price", justify="right")
        table.add_column("Fee", justify="right")

        for leg in leg_rows:
            table.add_row(
                leg.leg_id[:12] + "...",
                leg.venue,
                leg.instrument_venue_symbol,
                leg.order_id or "—",
                _format_leverage(leg.instrument_market_type, leg.leverage),
                leg.status,
                f"{leg.filled_amount:.6f}" if leg.filled_amount else "—",
                str(getattr(leg, "filled_qty_native", None) or "—"),
                str(getattr(leg, "quantity_unit", None) or "—"),
                f"${leg.avg_price:,.2f}" if leg.avg_price else "—",
                f"${leg.fee_usd:,.2f}" if leg.fee_usd else "—",
            )
        console.print(table)


def _render_list_table(intent_rows: list[Any]) -> None:
    """Render a list-intents table with rich."""
    if not intent_rows:
        console.print("[dim]No intents found.[/dim]")
        return

    table = Table(title="Recent Intents", show_header=True, header_style="bold")
    table.add_column("Intent ID")
    table.add_column("Status")
    table.add_column("Created")
    table.add_column("Base")
    table.add_column("Notional", justify="right")
    table.add_column("Side")
    table.add_column("Product")

    for row in intent_rows:
        status_color = _STATUS_COLORS.get(row.status, "white")
        try:
            raw = json.loads(row.raw_intent_json)
            base = raw.get("base", "?")
            notional = raw.get("total_notional_usd") or 0
            side = raw.get("side", "?")
            product = raw.get("product", "?")
        except (json.JSONDecodeError, TypeError):
            base = "?"
            notional = 0
            side = "?"
            product = "?"

        table.add_row(
            row.intent_id[:16] + "...",
            f"[{status_color}]{row.status}[/{status_color}]",
            row.created_at[:19] if row.created_at else "—",
            base,
            f"${notional:,.2f}",
            side,
            product,
        )
    console.print(table)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


@app.command()
def order(
    intent_id: str | None = typer.Option(None, "--intent-id", help="Stable request ID for idempotent retries"),
    base: str = typer.Option(..., help="Base asset, e.g. BTC"),
    quote_preference: str = typer.Option("USDT,USDC", help="Comma-separated quote preference"),
    product: str = typer.Option(..., help="spot or perp"),
    side: str = typer.Option(..., help="buy or sell"),
    order_type: str = typer.Option(..., "--type", help="market or limit"),
    total_notional_usd: float | None = typer.Option(None, help="USD budget; may be omitted only with --close-all"),
    split: str = typer.Option(
        ...,
        help=(
            "venue=ratio[:side[:product[:leverage]]],... "
            "(e.g. binance=0.5,hyperliquid=0.5:sell:perp:2). "
            "Use colons for per-leg overrides, not parentheses."
        ),
    ),
    leverage: int = typer.Option(1, help="Leverage (perp only)"),
    contract_type: str | None = typer.Option(None, "--contract-type", help="linear (default for perp) or inverse"),
    settlement_asset: str | None = typer.Option(None, "--settlement-asset", help="Settlement asset, e.g. USDT or BTC"),
    leg_contract_type: list[str] = typer.Option(
        [], "--leg-contract-type", help="Repeat venue=linear|inverse overrides"
    ),
    leg_settlement_asset: list[str] = typer.Option([], "--leg-settlement-asset", help="Repeat venue=asset overrides"),
    position_effect: str = typer.Option(
        "open", "--position-effect", help="open or close; close never reopens exposure"
    ),
    close_all: bool = typer.Option(False, "--close-all", help="Close the entire selected single perp position"),
    quantity_native: float | None = typer.Option(
        None, "--quantity-native", help="Exact native quantity for a single leg"
    ),
    limit_price: float = typer.Option(None, help="Limit price (limit orders only)"),
    max_slippage_pct: float = typer.Option(
        None,
        help=(
            "Max adverse price movement % from planning mid-price. "
            "Execution uses a protected limit order; default protection is 0.5%."
        ),
    ),
    max_spread_pct: float | None = typer.Option(None, help="Maximum orderbook spread %"),
    max_quote_age_ms: float = typer.Option(1000, help="Maximum quote age in milliseconds"),
    max_total_cost_usd: float | None = typer.Option(None, help="Maximum adverse price cost plus fees, all legs"),
    max_order_notional_usd: float | None = typer.Option(None, help="Maximum protected notional per split order"),
    min_fill_ratio: float = typer.Option(1.0, help="Minimum accepted fill ratio; below 1 requires a single leg"),
    compensation_slippage_pct: float = typer.Option(0.5, help="Compensation price tolerance % from actual fill"),
    reconcile_timeout: float = typer.Option(10, help="Reconciliation deadline seconds"),
    max_fee_usd: float = typer.Option(None, help="Max total fee USD"),
    max_funding_rate_pct: float = typer.Option(None, help="Max funding rate % (perp)"),
    execute_timeout: int = typer.Option(30, help="Execute phase timeout seconds"),
    time_in_force: str | None = typer.Option(
        None, "--time-in-force", help="GTC, IOC, or FOK. Default: IOC; unsupported choices are rejected."
    ),
    poll_interval_ms: int = typer.Option(
        500,
        "--poll-interval-ms",
        help="Poll interval ms for fill confirmation (adaptive: starts at 50ms, doubles up to this cap)",
    ),
    network: str = typer.Option("testnet", "--network", help="testnet or mainnet"),
    no_websocket: bool = typer.Option(
        False, "--no-websocket", help="Disable WebSocket fill confirmation; use HTTP polling only."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Plan + validate only, do not send orders"),
    yes: bool = typer.Option(False, "--yes", help="Skip confirmation prompt"),
    json_output: bool = typer.Option(False, "--json", help="Output as machine-readable JSON"),
):
    """Submit a coordinated multi-venue order."""
    # 1. Parse args
    try:
        split_result = parse_split(split)
        split_dict = split_result.ratios
        leg_configs = split_result.leg_configs
        _apply_leg_overrides(leg_contract_type, "contract_type", split_dict, leg_configs)
        _apply_leg_overrides(leg_settlement_asset, "settlement_asset", split_dict, leg_configs)
    except (typer.BadParameter, ValueError) as e:
        console.print(f"[red]Error parsing leg configuration: {e}[/red]")
        raise typer.Exit(EXIT_GENERAL_ERROR) from e

    quote_list = parse_quote_preference(quote_preference)

    try:
        target_network = NetworkType(network)
    except ValueError:
        raise typer.BadParameter(f"Invalid network '{network}'. Use 'testnet' or 'mainnet'.") from None

    # 2. Build Intent
    intent_id = intent_id or str(uuid.uuid4())
    try:
        intent = Intent(
            intent_id=intent_id,
            base=base,
            quote_preference=quote_list,
            product=product,  # type: ignore[arg-type]
            side=side,  # type: ignore[arg-type]
            order_type=order_type,  # type: ignore[arg-type]
            total_notional_usd=total_notional_usd,
            split=split_dict,
            leverage=leverage,
            limit_price=limit_price,
            max_slippage_pct=max_slippage_pct,
            max_spread_pct=max_spread_pct,
            max_quote_age_ms=max_quote_age_ms,
            max_total_cost_usd=max_total_cost_usd,
            max_order_notional_usd=max_order_notional_usd,
            min_fill_ratio=min_fill_ratio,
            compensation_slippage_pct=compensation_slippage_pct,
            reconcile_timeout_seconds=reconcile_timeout,
            max_fee_usd=max_fee_usd,
            max_funding_rate_pct=max_funding_rate_pct,
            execute_timeout_seconds=execute_timeout,
            time_in_force=time_in_force,  # type: ignore[arg-type]
            leg_configs=leg_configs,
            contract_type=contract_type,
            settlement_asset=settlement_asset,
            position_effect=position_effect,
            close_all=close_all,
            quantity_native=quantity_native,
        )
    except ValueError as e:
        console.print(f"[red]Invalid intent: {e}[/red]")
        raise typer.Exit(EXIT_GENERAL_ERROR) from e

    # 2.5. Pre-check against instrument cache (fail fast for clearly impossible orders)
    _precheck_instruments(
        base,
        product,
        split_dict,
        leg_configs,
        network=target_network,
        contract_type=contract_type,
        settlement_asset=settlement_asset,
    )

    # 3. Confirmation prompt
    if not yes and not dry_run and not json_output:
        amount_label = "all position" if close_all else f"${total_notional_usd:,.2f}"
        console.print(f"\nOrder: {position_effect} {side} {amount_label} {base} ({product}, {network})")
        console.print(f"Split: {', '.join(f'{v}={p * 100:.0f}%' for v, p in split_dict.items())}")
        if leg_configs:
            overrides = []
            for venue, lc in leg_configs.items():
                parts = [venue]
                if lc.side:
                    parts.append(f"side={lc.side}")
                if lc.product:
                    parts.append(f"product={lc.product}")
                if lc.leverage:
                    parts.append(f"leverage={lc.leverage}x")
                if lc.contract_type:
                    parts.append(f"contract_type={lc.contract_type}")
                if lc.settlement_asset:
                    parts.append(f"settlement_asset={lc.settlement_asset}")
                overrides.append(":".join(parts))
            console.print(f"Leg overrides: {', '.join(overrides)}")
        console.print(f"Quote preference: {', '.join(quote_list)}")
        console.print(f"Type: {order_type}")
        if limit_price:
            console.print(f"Limit price: ${limit_price:,.2f}")
        if max_slippage_pct:
            console.print(f"Max slippage: {max_slippage_pct}%")

        confirmed = typer.confirm("\nProceed?")
        if not confirmed:
            console.print("[dim]Order cancelled.[/dim]")
            raise typer.Exit(0)

    # 4. Build orchestrator and submit
    async def _run() -> dict[str, Any]:
        from src.cli.bootstrap import build_orchestrator
        from src.coordinator.timing import TimingCollector

        timing = TimingCollector()
        timing.mark("bootstrap")
        orch = await build_orchestrator(
            target_network=target_network, poll_interval_ms=poll_interval_ms, use_websocket=not no_websocket
        )
        timing.bootstrap_ms = timing.pop("bootstrap")

        try:
            from src.strategy.onefill.service import OneFillService

            result = await OneFillService(orch).submit(intent, dry_run=dry_run, timing=timing)
        finally:
            await orch.close()
        return result

    try:
        result = asyncio.run(_run())
    except FileNotFoundError as e:
        console.print(f"[red]Config error: {e}[/red]")
        raise typer.Exit(EXIT_GENERAL_ERROR) from e
    except Exception as e:
        console.print(f"[red]Unexpected error: {e}[/red]")
        logger.exception("Order submission failed")
        raise typer.Exit(EXIT_GENERAL_ERROR) from e

    # 5. Output
    if json_output:
        output = _to_json_output(result, intent)
        console.print(json.dumps(output, indent=2, default=str))
    else:
        _render_order_result(result, intent)

    # 6. Exit with correct code
    status = result.get("status", "UNKNOWN")
    exit_code = _STATUS_TO_EXIT.get(status, EXIT_GENERAL_ERROR)
    raise typer.Exit(exit_code)


@app.command()
def query(intent_id: str = typer.Argument(...), json_output: bool = typer.Option(False, "--json")):
    """Query an intent by ID."""

    async def _run():
        from src.cli.bootstrap import build_store

        store = await build_store()
        try:
            intent_row = await store.get_intent(intent_id)
            if intent_row is None:
                console.print(f"[red]Intent '{intent_id}' not found.[/red]")
                return 1, None

            leg_rows = await store.get_legs_for_intent(intent_id)
            if json_output:
                from dataclasses import asdict

                orders = [asdict(order) for leg in leg_rows for order in await store.get_orders_for_leg(leg.leg_id)]
                return 0, {"intent": asdict(intent_row), "legs": [asdict(leg) for leg in leg_rows], "orders": orders}
            return 0, (intent_row, leg_rows)
        finally:
            await store.close()

    try:
        exit_code, data = asyncio.run(_run())
    except Exception as e:
        console.print(f"[red]Error: {e}[/red]")
        raise typer.Exit(EXIT_GENERAL_ERROR) from e

    if exit_code != 0 or data is None:
        raise typer.Exit(exit_code)

    if json_output:
        console.print_json(data=data)
        raise typer.Exit(0)
    intent_row, leg_rows = data
    _render_query_result(intent_row, leg_rows)
    raise typer.Exit(0)


@app.command()
def status(
    intent_id: str = typer.Argument(...),
    refresh: bool = typer.Option(False, "--refresh", help="Read venue order and position state; never submit orders"),
    network: str = typer.Option("testnet", "--network", help="Network of the persisted intent"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Read persisted status, optionally reconciling it with the exchange."""
    if not refresh:
        query(intent_id, json_output)
        return
    try:
        target_network = NetworkType(network)
    except ValueError:
        raise typer.BadParameter("network must be testnet or mainnet") from None

    async def _refresh():
        from src.cli.bootstrap import build_orchestrator

        orch = await build_orchestrator(target_network=target_network, use_websocket=False)
        try:
            return await orch.refresh_status(intent_id)
        finally:
            await orch.close()

    try:
        result = asyncio.run(_refresh())
    except Exception as exc:
        console.print(f"[red]Status refresh failed for {intent_id}: {exc}[/red]")
        raise typer.Exit(EXIT_GENERAL_ERROR) from exc
    console.print_json(data=result) if json_output else console.print(result)


@app.command(name="binance-smoke")
def binance_smoke(
    network: str = typer.Option("testnet", "--network", help="testnet (Demo) or mainnet"),
    family: str = typer.Option("spot", "--family", help="spot, usdm, or coinm"),
    base: str = typer.Option("BTC", "--base", help="Base asset to check"),
    account: bool = typer.Option(False, "--account", help="Also read the selected account and position"),
    allow_orders: bool = typer.Option(False, "--allow-orders", help="Explicitly permit a protected Demo round trip"),
    notional_cap: float | None = typer.Option(
        None, "--notional-cap", help="Required finite positive USD cap for orders"
    ),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Check one Binance product; order submission requires explicit Demo authorization."""
    from math import isfinite

    if family not in {"spot", "usdm", "coinm"}:
        raise typer.BadParameter("family must be spot, usdm, or coinm")
    try:
        target_network = NetworkType(network)
    except ValueError:
        raise typer.BadParameter("network must be testnet or mainnet") from None
    if allow_orders and (
        target_network is not NetworkType.TESTNET
        or notional_cap is None
        or not isfinite(notional_cap)
        or notional_cap <= 0
    ):
        raise typer.BadParameter("--allow-orders requires --network testnet and a positive finite --notional-cap")

    async def _check():
        from dataclasses import asdict

        from src.cli.bootstrap import build_orchestrator
        from src.exchange.factory import ExchangeFactory

        configs, credentials = load_exchange_configuration(target_network=target_network, venues=("binance",))
        configs["binance"]["market_families"] = [family]
        if allow_orders:
            from src.cli.runtime import get_database_path

            get_database_path()
        exchanges = await ExchangeFactory.initialize_exchanges(configs, credentials, fail_fast=True)
        exchange = exchanges["binance"]
        exchange.execution_account_id = str(configs["binance"].get("account_id", "default"))
        orch = None
        transferred = False
        try:
            family_errors = getattr(exchange, "family_errors", {})
            if family in family_errors:
                raise RuntimeError(f"binance {family}: {family_errors[family]}")
            candidates = [
                instrument
                for instrument in await exchange.list_markets()
                if instrument.base.symbol.upper() == base.upper()
                and instrument.network is target_network
                and instrument.listing_status == "trading"
                and (
                    instrument.market_type == "spot"
                    if family == "spot"
                    else instrument.market_type == "perp" and instrument.is_inverse == (family == "coinm")
                )
            ]
            candidates.sort(key=lambda instrument: (instrument.quote.symbol != "USDT", instrument.venue_symbol))
            if not candidates:
                raise RuntimeError(f"binance {family}: no active {base} instrument on {network}")
            instrument = candidates[0]
            book = await exchange.fetch_orderbook(instrument.venue_symbol, limit=5)
            if not book.get("bids") or not book.get("asks"):
                raise RuntimeError(f"binance {family}: empty order book for {instrument.venue_symbol}")
            credentials_configured = exchange.has_credentials(instrument)
            result = {
                "status": "PUBLIC_OK",
                "venue": "binance",
                "network": network,
                "family": family,
                "symbol": instrument.venue_symbol,
                "credentials_configured": credentials_configured,
                "account_check": "not_requested",
                "family_errors": family_errors,
                "orders_sent": False,
            }
            if account or allow_orders:
                if not credentials_configured:
                    raise RuntimeError(f"binance {family}: private credentials are required for this check")
                result["account"] = asdict(await exchange.fetch_order_account(instrument))
                if family != "spot":
                    result["position"] = asdict(await exchange.fetch_order_position(instrument))
                result["account_check"] = "passed"
                result["status"] = "ACCOUNT_OK"
            if allow_orders:
                transferred = True
                orch = await build_orchestrator(_exchanges=exchanges, use_websocket=False)
                result["roundtrip"] = await orch.smoke_roundtrip(instrument, notional_cap)
                result["status"] = result["roundtrip"].get("status", "UNKNOWN")
                result["orders_sent"] = result["roundtrip"].get("orders_sent", False)
            return result
        finally:
            if orch is not None:
                await orch.close()
            elif not transferred:
                await exchange.close()

    try:
        result = asyncio.run(_check())
    except Exception as exc:
        console.print(f"[red]Binance {family} smoke failed: {exc}[/red]")
        raise typer.Exit(EXIT_GENERAL_ERROR) from exc
    console.print_json(data=result) if json_output else console.print(result)
    if result["status"] not in {"PUBLIC_OK", "ACCOUNT_OK", "CLOSED"}:
        raise typer.Exit(EXIT_NEEDS_MANUAL)


@app.command()
def list_intents(
    status: str = typer.Option(None, "--status", help="Filter by status"),
):
    """List recent intents."""

    async def _run():
        from src.cli.bootstrap import build_store

        store = await build_store()
        try:
            rows = await store.list_intents(status=status, limit=50)
            return rows
        finally:
            await store.close()

    try:
        rows = asyncio.run(_run())
    except Exception as e:
        console.print(f"[red]Error: {e}[/red]")
        raise typer.Exit(EXIT_GENERAL_ERROR) from e

    _render_list_table(rows)
    raise typer.Exit(0)


@app.command()
def cancel(intent_id: str = typer.Argument(...)):
    """Cancel a non-terminal intent."""

    async def _run():
        from src.cli.bootstrap import build_store
        from src.coordinator.orchestrator import cancel_pending_intent

        store = await build_store()
        try:
            result = await cancel_pending_intent(store, intent_id)
            if result.get("is_duplicate"):
                console.print(
                    f"[yellow]Cannot cancel: intent {intent_id} is already in "
                    f"terminal state '{result['status']}'[/yellow]"
                )
            else:
                console.print(f"[green]Intent {intent_id} cancelled (set to REJECTED).[/green]")
        finally:
            await store.close()

    try:
        asyncio.run(_run())
    except Exception as e:
        console.print(f"[red]Error: {e}[/red]")
        raise typer.Exit(EXIT_GENERAL_ERROR) from e

    raise typer.Exit(0)


@app.command()
def ack(
    intent_id: str = typer.Argument(...),
    network: str = typer.Option(
        "testnet", "--network", help="Original network; venue evidence is checked before unblocking"
    ),
):
    """Acknowledge a ROLLED_BACK_FAILED intent and unblock the system.

    Operator confirms they have reviewed any residual exposure on the venues
    and is ready to resume submitting new intents. Transitions the intent
    from ROLLED_BACK_FAILED to RESOLVED_MANUAL (terminal, non-blocking).
    """

    try:
        target_network = NetworkType(network)
    except ValueError:
        raise typer.BadParameter("network must be testnet or mainnet") from None

    async def _run():
        from src.cli.bootstrap import build_orchestrator

        orch = await build_orchestrator(target_network=target_network, use_websocket=False)
        try:
            result = await orch.acknowledge(intent_id)
            if result.get("status") != "RESOLVED_MANUAL":
                raise ValueError(f"Intent {intent_id} cannot be acknowledged: {result}")
            console.print(
                f"[green]Intent {intent_id} acknowledged (RESOLVED_MANUAL). Other unresolved intents remain blocking.[/green]"
            )
            return 0
        finally:
            await orch.close()

    try:
        exit_code = asyncio.run(_run())
    except Exception as e:
        console.print(f"[red]Error: {e}[/red]")
        raise typer.Exit(EXIT_GENERAL_ERROR) from e

    raise typer.Exit(exit_code)


@app.command()
def recover(
    intent_id: str | None = typer.Option(None, help="Settle an interrupted intent; never retries NEEDS_MANUAL"),
    network: str = typer.Option("testnet", help="Network for interrupted order recovery"),
):
    """List ROLLED_BACK_FAILED (a.k.a. NEEDS_MANUAL) intents and guide resolution."""

    async def _run():
        from src.cli.bootstrap import build_store

        store = await build_store()
        try:
            rows = await store.list_intents(status=BLOCKING_STATE, limit=50)
            return rows
        finally:
            await store.close()

    if intent_id is not None:

        async def _resume():
            from src.cli.bootstrap import build_orchestrator

            orch = await build_orchestrator(target_network=NetworkType(network))
            try:
                return await orch.recover(intent_id)
            finally:
                await orch.close()

        try:
            result = asyncio.run(_resume())
        except Exception as exc:
            console.print(f"[red]Recovery failed: {exc}[/red]")
            raise typer.Exit(EXIT_GENERAL_ERROR) from exc
        console.print_json(data=result)
        raise typer.Exit(EXIT_NEEDS_MANUAL if result["status"] == BLOCKING_STATE else 0)

    try:
        rows = asyncio.run(_run())
    except Exception as e:
        console.print(f"[red]Error: {e}[/red]")
        raise typer.Exit(EXIT_GENERAL_ERROR) from e

    if not rows:
        console.print("[green]No intents need manual recovery.[/green]")
        raise typer.Exit(0)

    console.print(f"[yellow]{len(rows)} intent(s) need manual recovery:[/yellow]\n")

    for row in rows:
        try:
            raw = json.loads(row.raw_intent_json)
            summary = (
                f"{raw.get('side', '?')} ${(raw.get('total_notional_usd') or 0):,.2f} "
                f"{raw.get('base', '?')} ({raw.get('product', '?')})"
            )
        except (json.JSONDecodeError, TypeError):
            summary = "(unable to parse intent)"

        panel = Panel(
            Text(
                f"Intent: {row.intent_id}\n"
                f"Status: {row.status}\n"
                f"Created: {row.created_at}\n"
                f"Summary: {summary}\n\n"
                "Suggested action: Review positions manually on each venue, then\n"
                f"run `omnitrade-quant onefill ack {row.intent_id}` to unblock the system."
            ),
            title=f"ROLLED_BACK_FAILED — {row.intent_id[:16]}...",
            border_style="red",
        )
        console.print(panel)

    raise typer.Exit(0)


@app.command()
def venues():
    """List configured venues and their connection status."""
    from src.cli.runtime import get_runtime_config

    config_path = get_runtime_config().exchanges

    if not config_path.exists():
        console.print(
            f"[red]Config file not found at {config_path}[/red]\n"
            "[dim]Check the exchanges path in the shared runtime profile.[/dim]"
        )
        raise typer.Exit(EXIT_GENERAL_ERROR)

    try:
        with open(config_path) as f:
            config_data = yaml.safe_load(f)
    except Exception as e:
        console.print(f"[red]Failed to read config: {e}[/red]")
        raise typer.Exit(EXIT_GENERAL_ERROR) from e

    exchanges_config = config_data.get("exchanges", {})
    if not exchanges_config:
        console.print("[dim]No exchanges configured.[/dim]")
        raise typer.Exit(0)

    # Try to load registry for instrument counts
    instrument_counts: dict[str, int] = {}
    registry_loaded = False
    try:
        from src.market.registry import InstrumentRegistry

        async def _load_registry():
            registry = InstrumentRegistry()
            # We can't easily build exchanges here without secrets,
            # so just check what we can
            return registry

        registry = asyncio.run(_load_registry())
        if registry.instrument_count > 0:
            registry_loaded = True
    except Exception:
        pass

    table = Table(title="Configured Venues", show_header=True, header_style="bold")
    table.add_column("Name", style="cyan")
    table.add_column("Type")
    table.add_column("Enabled")
    table.add_column("Default Network")
    table.add_column("Symbols")

    for name, cfg in exchanges_config.items():
        enabled = "Yes" if cfg.get("enabled", False) else "No"
        symbols = ", ".join(cfg.get("symbols", [])) if cfg.get("symbols") else "—"
        count_str = f" ({instrument_counts[name]})" if name in instrument_counts else ""
        table.add_row(
            name + count_str,
            cfg.get("type", "?"),
            f"[green]{enabled}[/green]" if enabled == "Yes" else f"[dim]{enabled}[/dim]",
            cfg.get("default_network", "?"),
            symbols,
        )

    console.print(table)

    if not registry_loaded:
        console.print(
            "\n[dim]Registry not loaded (instrument counts unavailable). "
            "Run `omnitrade-quant onefill order --dry-run` with valid secrets to populate.[/dim]"
        )

    raise typer.Exit(0)


@app.command()
def instruments(
    base: str = typer.Option(None, "--base", help="Filter by base asset (e.g. BTC)"),
    venue: str = typer.Option(None, "--venue", help="Filter by venue (e.g. binance)"),
    market: str = typer.Option(None, "--market", help="Filter by market type (spot or perp)"),
    network: str = typer.Option("testnet", "--network", help="testnet or mainnet (with --refresh)"),
    refresh: bool = typer.Option(False, "--refresh", help="Force re-fetch from exchanges"),
    json_output: bool = typer.Option(False, "--json", help="Output as machine-readable JSON"),
):
    """List available trading pairs from the local instrument cache.

    Examples:
        omnitrade-quant onefill instruments --base BTC
        omnitrade-quant onefill instruments --venue binance --market perp
        omnitrade-quant onefill instruments --refresh
    """
    try:
        target_network = NetworkType(network)
    except ValueError:
        raise typer.BadParameter(f"Invalid network '{network}'. Use 'testnet' or 'mainnet'.") from None

    async def _run():
        from src.cli.bootstrap import build_orchestrator, build_store

        if refresh:
            orch = await build_orchestrator(target_network=target_network)
            try:
                await orch.refresh_instruments()
                console.print("[green]Instrument cache refreshed.[/green]")
            finally:
                await orch.close()
            return None

        store = await build_store()
        try:
            cache_age = await store.instrument_cache_age()
            if cache_age is None:
                console.print(
                    "[yellow]No instrument cache found. Run `omnitrade-quant onefill order --dry-run` "
                    "or `omnitrade-quant onefill instruments --refresh` to populate it first.[/yellow]"
                )
                return None

            rows = await store.load_instruments_by_query(
                base=base,
                venue=venue,
                market_type=market,
            )
            return rows, cache_age
        finally:
            await store.close()

    try:
        data = asyncio.run(_run())
    except Exception as e:
        console.print(f"[red]Error: {e}[/red]")
        raise typer.Exit(EXIT_GENERAL_ERROR) from e

    if data is None:
        raise typer.Exit(0)

    rows, cache_age = data

    if json_output:
        result = {
            "cached_at": cache_age,
            "count": len(rows),
            "instruments": [
                {
                    "venue": r.venue,
                    "market_type": r.market_type,
                    "network": r.network,
                    "contract_type": ("inverse" if r.is_inverse else "linear") if r.market_type == "perp" else None,
                    "settlement_asset": r.settlement_asset,
                    "contract_size": r.contract_size,
                    "quantity_unit": r.quantity_unit,
                    "base": r.base,
                    "quote": r.quote,
                    "venue_symbol": r.venue_symbol,
                    "min_qty": r.min_qty,
                    "qty_step": r.qty_step,
                    "min_notional": r.min_notional,
                    "taker_fee_rate": r.taker_fee_rate,
                    "maker_fee_rate": r.maker_fee_rate,
                    "listing_status": r.listing_status,
                }
                for r in rows
            ],
        }
        console.print(json.dumps(result, indent=2, default=str))
        raise typer.Exit(0)

    if not rows:
        filters = []
        if base:
            filters.append(f"base={base}")
        if venue:
            filters.append(f"venue={venue}")
        if market:
            filters.append(f"market={market}")
        filter_str = ", ".join(filters) if filters else "any"
        console.print(f"[dim]No instruments found for {filter_str}.[/dim]")
        console.print("[dim]Run `omnitrade-quant onefill instruments --refresh` to update the cache.[/dim]")
        raise typer.Exit(0)

    table = Table(title=f"Instruments (cached: {cache_age[:19]})", show_header=True, header_style="bold")
    table.add_column("Venue", style="cyan")
    table.add_column("Network")
    table.add_column("Market")
    table.add_column("Contract / settle")
    table.add_column("Qty unit / size")
    table.add_column("Base")
    table.add_column("Quote")
    table.add_column("Min Notional", justify="right")
    table.add_column("Min Qty", justify="right")
    table.add_column("Status")

    for r in rows:
        table.add_row(
            r.venue,
            r.network,
            r.market_type,
            f"{('inverse' if r.is_inverse else 'linear') if r.market_type == 'perp' else 'spot'} / {r.settlement_asset or '—'}",
            f"{r.quantity_unit} / {r.contract_size:g}",
            r.base,
            r.quote,
            f"${r.min_notional:,.2f}" if r.min_notional else "—",
            f"{r.min_qty:.6g}" if r.min_qty else "—",
            r.listing_status,
        )

    console.print(table)
    console.print(f"\n[dim]{len(rows)} instrument(s). Cached at {cache_age[:19]}.[/dim]")
    raise typer.Exit(0)
