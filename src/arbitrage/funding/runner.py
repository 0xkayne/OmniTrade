"""AutoArbRunner — continuous funding-rate arbitrage daemon.

Ties together FundingRateMonitor (scan), FundingRateComparator (signal),
HedgedPositionManager (track), and Orchestrator (execute) into a single
long-running loop: scan → decide → execute → repeat.
"""

from __future__ import annotations

import asyncio
import logging
import time
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from src.coordinator.intent import Intent
from src.coordinator.result import IntentResult
from src.market.pair_matcher import CrossVenuePair
from src.market.quote_fetcher import QuoteFetcher

if TYPE_CHECKING:
    from src.arbitrage.funding.comparator import FundingSpread
    from src.arbitrage.funding.monitor import FundingRateMonitor
    from src.arbitrage.funding.position_manager import HedgedPosition, HedgedPositionManager

logger = logging.getLogger(__name__)


@dataclass
class ArbConfig:
    """Tunable parameters for the auto arb runner."""

    min_spread_pct: float = 0.01  # minimum abs spread to open (percentage, e.g. 0.01 = 0.01%)
    exit_spread_pct: float = 0.001  # spread below which to close (percentage)
    notional_per_leg: float = 1000.0  # USD notional per leg
    max_positions: int = 5  # max concurrent hedged positions
    interval_seconds: int = 60  # seconds between scans
    dry_run: bool = False  # if True, only log decisions — never send orders


class AutoArbRunner:
    """Continuous automated funding rate arbitrage.

    Usage::

        runner = AutoArbRunner(monitor, position_manager, submit_intent, config)
        await runner.run()
    """

    def __init__(
        self,
        monitor: FundingRateMonitor,
        position_manager: HedgedPositionManager,
        submit_intent: Callable[[Intent], Awaitable[IntentResult]],
        config: ArbConfig | None = None,
        base_filter: list[str] | None = None,
        *,
        quote_fetcher: QuoteFetcher | None = None,
        get_position=None,
    ):
        self._monitor = monitor
        self._pm = position_manager
        self._submit_intent = submit_intent
        self._cfg = config or ArbConfig()
        self._base_filter = base_filter
        self._scan_count = 0
        self._quote_fetcher = quote_fetcher
        self._get_position = get_position

    # ── main loop ────────────────────────────────────────────

    async def run(self) -> None:
        """Start the continuous arbitrage loop.  Ctrl+C to stop."""
        async with self._pm.running():
            await self._run_loop()

    async def _run_loop(self) -> None:
        self._log_startup()
        try:
            while True:
                await self._tick()
                await asyncio.sleep(self._cfg.interval_seconds)
        except asyncio.CancelledError:
            logger.info("AutoArb daemon stopped.")

    async def _tick(self) -> None:
        self._scan_count += 1
        t0 = time.perf_counter()
        try:
            spreads = await self._monitor.scan_once(base_filter=self._base_filter)
        except Exception:
            logger.warning("Scan #%d failed", self._scan_count, exc_info=True)
            return

        if not spreads:
            return

        if not self._cfg.dry_run and self._get_position is not None:
            for spread in spreads:
                await self._pm.restore_open_position(spread.pair, self.task_id(spread.pair), self._get_position)
        open_positions = await self._pm.get_open_positions()
        open_bases = {p.pair.base for p in open_positions}

        logger.info(
            "Scan #%d: %d pair(s), %d signal(s), %d open position(s)",
            self._scan_count,
            len(spreads),
            sum(1 for s in spreads if s.signal != "none"),
            len(open_positions),
        )

        # Phase 1 — check existing positions for exit
        for pos in open_positions:
            if self._base_filter and pos.pair.base not in self._base_filter:
                continue
            matching = _find_spread(pos, spreads)
            if self._should_close(pos, matching):
                await self._close_position(pos)

        # Phase 2 — look for new entries
        for spread in spreads:
            if spread.signal == "none":
                continue
            if spread.pair.base in open_bases:
                continue  # already have a position on this base
            if len(open_positions) >= self._cfg.max_positions:
                break
            if abs(spread.spread or 0) * 100 < self._cfg.min_spread_pct:
                continue
            if self._should_open(spread):
                await self._open_position(spread)
                open_bases.add(spread.pair.base)
                open_positions = await self._pm.get_open_positions()

        elapsed_ms = (time.perf_counter() - t0) * 1000
        logger.debug("Tick #%d completed in %.0f ms", self._scan_count, elapsed_ms)

    # ── decision logic ────────────────────────────────────────

    def _should_open(self, spread: FundingSpread) -> bool:
        if spread.signal == "none":
            return False
        return spread.is_profitable

    def _should_close(self, pos: HedgedPosition, spread: FundingSpread | None) -> bool:
        if spread is None:
            logger.info("[%s] pair no longer tradable — closing", pos.position_id)
            return True
        if not spread.is_profitable:
            logger.info("[%s] spread no longer profitable after costs — closing", pos.position_id)
            return True
        long_venue = spread.pair.venue_a if (spread.spread or 0) > 0 else spread.pair.venue_b
        if long_venue != pos.pair.venue_a:
            logger.info("[%s] funding direction reversed — closing the original hedge", pos.position_id)
            return True
        return abs(spread.spread or 0) * 100 < self._cfg.exit_spread_pct

    # ── execution ─────────────────────────────────────────────

    @staticmethod
    def task_id(pair: CrossVenuePair) -> str:
        venues = ":".join(sorted((pair.venue_a, pair.venue_b)))
        return f"funding:{pair.instrument_a.network.value}:{pair.base}:{venues}"

    async def _open_position(self, spread: FundingSpread) -> None:
        """Size both legs to equal base exposure and record only actual success."""
        from src.arbitrage.sizing import match_arb_quantity
        from src.coordinator.intent import Intent, IntentLeg

        pair = spread.pair
        if spread.signal == "open_short_a_long_b":
            pair = replace(
                pair,
                venue_a=pair.venue_b,
                venue_b=pair.venue_a,
                instrument_a=pair.instrument_b,
                instrument_b=pair.instrument_a,
            )
        if self._cfg.dry_run:
            logger.info("[DRY-RUN] Would open %s hedge: long %s, short %s", pair.base, pair.venue_a, pair.venue_b)
            return
        try:
            if self._get_position is None:
                raise ValueError("funding execution requires the shared position ledger")
            if await self._pm.restore_open_position(pair, self.task_id(pair), self._get_position):
                return
            if self._quote_fetcher is None:
                raise ValueError("funding execution requires an injected quote fetcher")
            quotes = await asyncio.gather(
                *(self._quote_fetcher.fetch(inst) for inst in (pair.instrument_a, pair.instrument_b))
            )
            quantity = match_arb_quantity(
                pair.instrument_a,
                pair.instrument_b,
                quotes[0].mid_price * 1.005,
                quotes[1].mid_price * 1.005,
                self._cfg.notional_per_leg,
            )
            intent = Intent.from_legs(
                [
                    IntentLeg(
                        pair.instrument_a,
                        "buy",
                        quantity_native=quantity.qty_native_a,
                        limit_price=quotes[0].mid_price * 1.005,
                    ),
                    IntentLeg(
                        pair.instrument_b,
                        "sell",
                        quantity_native=quantity.qty_native_b,
                        limit_price=quotes[1].mid_price * 0.995,
                    ),
                ],
                owner="arbitrage.funding",
                task_id=self.task_id(pair),
                max_order_notional_usd=self._cfg.notional_per_leg,
                max_slippage_pct=0.5,
            )
            result = await self._submit_intent(intent)
            if result.get("status") != "ALL_FILLED":
                logger.error("%s: opening did not complete: %s", pair.base, result)
                return
            legs = {leg["venue"]: leg for leg in result.get("legs", [])}
            if any(venue not in legs or not legs[venue].get("leg_id") for venue in (pair.venue_a, pair.venue_b)):
                raise ValueError(f"{intent.intent_id}: completed result lacks the opening leg identities")
            await self._pm.record_open(
                pair=pair,
                notional_per_leg=self._cfg.notional_per_leg,
                intent_id=result["intent_id"],
                leg_long_id=legs[pair.venue_a]["leg_id"],
                leg_short_id=legs[pair.venue_b]["leg_id"],
                rate_a=spread.rate_a if pair.venue_a == spread.pair.venue_a else spread.rate_b,
                rate_b=spread.rate_b if pair.venue_b == spread.pair.venue_b else spread.rate_a,
            )
        except Exception:
            logger.error("Failed to open funding hedge for %s:\n%s", pair.base, traceback.format_exc())

    async def _close_position(self, pos: HedgedPosition) -> None:
        """Reduce exactly the quantities owned by this funding task."""
        from src.coordinator.intent import Intent, IntentLeg

        if self._cfg.dry_run:
            logger.info("[DRY-RUN] Would close %s", pos.position_id)
            return
        try:
            if self._get_position is None:
                raise ValueError(f"{pos.position_id}: funding close requires the shared position ledger")
            task_id = self.task_id(pos.pair)
            instruments = (pos.pair.instrument_a, pos.pair.instrument_b)
            inventories = [await self._get_position("arbitrage.funding", task_id, inst) for inst in instruments]
            quantities = [float(item["qty_native"]) if item else 0 for item in inventories]
            if quantities[0] <= 0 or quantities[1] >= 0:
                raise ValueError(f"{pos.position_id}: owned long/short quantities require explicit recovery")
            intent = Intent.from_legs(
                [
                    IntentLeg(instruments[0], "sell", quantity_native=quantities[0], position_effect="close"),
                    IntentLeg(instruments[1], "buy", quantity_native=-quantities[1], position_effect="close"),
                ],
                owner="arbitrage.funding",
                task_id=task_id,
                intent_id=f"{pos.position_id}:close",
            )
            result = await self._submit_intent(intent)
            if result.get("status") == "ALL_FILLED":
                await self._pm.record_close(pos.position_id, result["intent_id"])
                logger.info("[%s] %s: closed successfully", pos.position_id, pos.pair.base)
            else:
                logger.error("[%s] Close did not complete: %s", pos.position_id, result)
        except Exception:
            logger.error("[%s] Failed to close funding hedge:\n%s", pos.position_id, traceback.format_exc())

    # ── helpers ───────────────────────────────────────────────

    def _log_startup(self) -> None:
        logger.info(
            "AutoArb daemon started: interval=%ds, min_spread=%.3f%%, "
            "exit_spread=%.3f%%, notional=$%.0f/leg, max_positions=%d, "
            "bases=%s, dry_run=%s",
            self._cfg.interval_seconds,
            self._cfg.min_spread_pct,
            self._cfg.exit_spread_pct,
            self._cfg.notional_per_leg,
            self._cfg.max_positions,
            self._base_filter or "all",
            self._cfg.dry_run,
        )
        if self._cfg.dry_run:
            logger.info("DRY-RUN mode — no orders will be sent")


# ── helpers ───────────────────────────────────────────────────


def _find_spread(pos: HedgedPosition, spreads: list[FundingSpread]) -> FundingSpread | None:
    position_keys = {pos.pair.instrument_a.instrument_key, pos.pair.instrument_b.instrument_key}
    for s in spreads:
        if (
            s.pair.base == pos.pair.base
            and {
                s.pair.instrument_a.instrument_key,
                s.pair.instrument_b.instrument_key,
            }
            == position_keys
        ):
            return s
    return None
