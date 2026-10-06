"""
Orchestrator: wires Planner -> Validator -> Executor -> Reconciler into one pipeline.

Usage:
    orch = Orchestrator(registry, quote_fetcher, exchanges, store)
    result = await orch.submit(intent)
"""

from __future__ import annotations

import contextlib
import datetime
import json
import time
from typing import TYPE_CHECKING, Any

from .executor import Executor
from .leg_context import deserialize_leg_context, validate_leg_position
from .leg_orders import LegOrderManager
from .planner import Planner
from .reconciler import Reconciler
from .result import IntentLegResult, IntentResult
from .state_machine import BLOCKING_STATE, TERMINAL_STATES
from .timing import TimingCollector
from .validator import Validator

if TYPE_CHECKING:
    from src.exchange.base import BaseExchange
    from src.market.quote_fetcher import QuoteFetcher
    from src.market.registry import InstrumentRegistry
    from src.persistence.store import PersistenceStore

    from .intent import Intent


async def cancel_pending_intent(store: PersistenceStore, intent_id: str) -> IntentResult:
    """Cancel an unsubmitted request without venue I/O or losing owned inventory."""
    async with store.execution_lock():
        row = await store.get_intent(intent_id)
        if row is None:
            raise ValueError(f"Intent '{intent_id}' not found.")
        if row.status in TERMINAL_STATES:
            result = await store.get_execution_result(intent_id) or {"intent_id": intent_id, "status": row.status}
            return {**result, "status": row.status, "is_duplicate": True, "reason": "Intent is already terminal"}
        if row.status not in ("PENDING", "VALIDATED") or await store.get_legs_for_intent(intent_id):
            raise ValueError(
                f"Intent {intent_id} may have live orders. Use omnitrade-quant onefill recover --intent-id {intent_id} "
                "with the original network after the executor stops."
            )
        raw = json.loads(row.raw_intent_json)
        result = {
            "intent_id": intent_id,
            "status": "REJECTED",
            "reason": "Cancelled before orders were persisted",
            "legs": [],
            "schema_version": raw.get("schema_version", 1),
            "owner": raw.get("owner", ""),
            "task_id": raw.get("task_id", ""),
            "run_id": raw.get("run_id", ""),
        }
        await store.finish_execution(intent_id, result, [])
        return result


class Orchestrator:
    """Orchestrates the full Omnitrade pipeline: Plan -> Validate -> Execute -> Reconcile.

    All four phases run sequentially. Planner and Validator have no side effects;
    Executor and Reconciler modify state via the PersistenceStore.
    """

    def __init__(
        self,
        registry: InstrumentRegistry,
        quote_fetcher: QuoteFetcher,
        exchanges: dict[str, BaseExchange],
        store: Any,  # PersistenceStore
        poll_interval_ms: int = 500,
        risk_validator: Any = None,  # RiskValidator
        use_websocket: bool = True,
        metrics: Any = None,  # MetricsEmitter (defaults to no-op)
    ):
        from src.observability.metrics import NoopMetrics

        self._registry = registry
        self._quote_fetcher = quote_fetcher
        self._exchanges = exchanges
        self._store = store
        self._risk_validator = risk_validator
        self._metrics = metrics or NoopMetrics()
        from .inventory import ExecutionInventory

        self._inventory = ExecutionInventory(store, exchanges, quote_fetcher)

        self._planner = Planner(registry, quote_fetcher, exchanges)
        self._validator = Validator(exchanges)
        self._executor = Executor(
            exchanges,
            store,
            poll_interval_ms=poll_interval_ms,
            use_websocket=use_websocket,
            quote_fetcher=quote_fetcher,
            metrics=self._metrics,
        )
        self._reconciler = Reconciler(exchanges, store, quote_fetcher=quote_fetcher, metrics=self._metrics)

    async def submit(
        self, intent: Intent, dry_run: bool = False, timing: TimingCollector | None = None
    ) -> IntentResult:
        async with self._store.execution_lock():
            result = await self._submit(intent, dry_run, timing)
            if not result.get("is_duplicate") and await self._store.get_intent(intent.intent_id):
                await self._finish_result(intent, result)
            return result

    async def _submit(
        self, intent: Intent, dry_run: bool, timing: TimingCollector | None, *, is_roundtrip: bool = False
    ) -> dict:
        """Run the full pipeline for an Intent.

        Returns a dict with keys: status, intent_id, plan (if dry_run), legs, summary, timing.
        """
        if timing is None:
            timing = TimingCollector()

        existing = await self._store.get_intent(intent.intent_id)
        if existing is not None:
            from dataclasses import asdict

            submitted = asdict(intent)
            previous = asdict(type(intent)(**json.loads(existing.raw_intent_json)))
            submitted.pop("created_at", None)
            previous.pop("created_at", None)
            if submitted != previous:
                raise ValueError(f"Intent {intent.intent_id} already exists with different parameters")
            result = await self.query(intent.intent_id)
            result["is_duplicate"] = True
            return result

        # 1. Block if NEEDS_MANUAL
        if await self._store.count_intents_with_status(BLOCKING_STATE) > 0:
            return {
                "status": "REJECTED",
                "intent_id": intent.intent_id,
                "reason": "System is blocked by NEEDS_MANUAL (ROLLED_BACK_FAILED). Manual intervention required.",
                "legs": [],
                "timing": timing.to_dict(),
            }

        for status in ("PENDING", "VALIDATED", "EXECUTING", "PARTIAL_FILLED", "ROLLING_BACK", "EXECUTE_TIMEOUT"):
            if await self._store.count_intents_with_status(status):
                return {
                    "status": "REJECTED",
                    "intent_id": intent.intent_id,
                    "legs": [],
                    "reason": f"Unfinished {status} intent requires recovery before new orders",
                }

        blocker = await self._store.legacy_arbitrage_blocker(
            incoming_intent_id=intent.intent_id,
            incoming_owner=intent.owner,
            incoming_task_id=intent.task_id,
        )
        if blocker:
            return {"status": "REJECTED", "intent_id": intent.intent_id, "reason": blocker, "legs": []}

        # Set created_at if not already set
        if not intent.created_at:
            intent.created_at = datetime.datetime.now(datetime.timezone.utc).isoformat()

        # 2. Persist intent as PENDING
        await self._store.create_intent(intent, status="PENDING")
        self._metrics.increment("intent.submitted", tags={"product": intent.product, "side": intent.side})

        # 3. Plan first. Balance validation depends on the resolved leg
        # market_type, because spot and perp/swap can live in different accounts.
        timing.mark("plan")
        plan = await self._planner.plan(intent, timing=timing)
        timing.plan_ms = timing.pop("plan")

        # 4. Dry run? Return plan info without executing
        if dry_run:
            validation = await self._validator.validate(plan, timing=timing) if plan.is_acceptable else None
            risk = (
                await self._risk_validator.check(intent, plan, reserve_admission=False)
                if plan.is_acceptable and self._risk_validator
                else None
            )
            await self._store.update_intent_status(intent.intent_id, "DRY_RUN")
            await self._store.append_event(intent.intent_id, "dry_run_completed", {"orders_sent": False})
            return {
                "status": "DRY_RUN",
                "intent_id": intent.intent_id,
                "plan": {
                    "legs": [
                        {
                            "venue": leg.venue,
                            "instrument": leg.instrument.venue_symbol,
                            "market_type": leg.instrument.market_type,
                            "side": leg.side,
                            "leverage": leg.leverage,
                            "quote_matched": leg.quote_matched,
                            "planned_notional_usd": leg.planned_notional_usd,
                            "planned_qty_base": leg.planned_qty_base,
                            "planned_qty_native": str(leg.native_qty),
                            "quantity_unit": leg.instrument.quantity_unit,
                            "settlement_asset": leg.instrument.settlement_asset.symbol
                            if leg.instrument.settlement_asset
                            else None,
                            "contract_type": "inverse"
                            if leg.instrument.is_inverse
                            else "linear"
                            if leg.instrument.market_type == "perp"
                            else None,
                            "position_effect": leg.position_effect,
                            "estimated_avg_price": leg.estimated_fill.avg_price,
                            "estimated_slippage_pct": leg.estimated_fill.slippage_pct,
                            "estimated_fee_usd": leg.estimated_fee_usd,
                        }
                        for leg in plan.legs
                    ],
                    "rejected_venues": [{"venue": v, "reason": r} for v, r in plan.rejected_venues],
                    "aggregate": {
                        "estimated_avg_price": plan.aggregate_estimated_avg_price,
                        "estimated_fee_usd": plan.aggregate_estimated_fee_usd,
                    },
                    "is_acceptable": plan.is_acceptable,
                },
                "validation_failures": validation.failures if validation else [],
                "risk_failures": risk.failures if risk else [],
                "legs": [],
                "timing": timing.to_dict(),
            }

        if intent.owner and intent.schema_version == 2:
            dust_result = await self._inventory.close_dust(intent, self._registry)
            if dust_result is not None:
                return dust_result

        if not plan.is_acceptable:
            await self._store.update_intent_status(intent.intent_id, "REJECTED")
            return {
                "status": "REJECTED",
                "intent_id": intent.intent_id,
                "reason": f"Plan not acceptable: {'; '.join(plan.rejection_reasons)}",
                "rejected_venues": [{"venue": v, "reason": r} for v, r in plan.rejected_venues],
                "legs": [],
                "timing": timing.to_dict(),
            }

        # 5. Validate
        timing.mark("validate")
        validation = await self._validator.validate(plan, timing=timing)
        timing.validate_ms = timing.pop("validate")
        if not validation.is_valid:
            await self._store.update_intent_status(intent.intent_id, "REJECTED")
            return {
                "status": "REJECTED",
                "intent_id": intent.intent_id,
                "reason": "Validation failed",
                "validation_failures": [{"venue": v, "reason": r} for v, r in validation.failures],
                "legs": [],
                "timing": timing.to_dict(),
            }

        # Validation passed — transition to VALIDATED
        await self._store.update_intent_status(intent.intent_id, "VALIDATED")

        # 5.5 Risk check (after Validate, before Execute)
        if self._risk_validator is not None:
            risk_result = await self._risk_validator.check(intent, plan)
            if not risk_result.is_allowed:
                await self._store.update_intent_status(intent.intent_id, "REJECTED")
                return {
                    "status": "REJECTED",
                    "intent_id": intent.intent_id,
                    "reason": "Risk check failed",
                    "risk_failures": risk_result.failures,
                    "legs": [],
                    "timing": timing.to_dict(),
                }

        try:
            await self._inventory.reserve(plan)
        except ValueError as exc:
            await self._store.update_intent_status(intent.intent_id, "REJECTED")
            return {"status": "REJECTED", "intent_id": intent.intent_id, "reason": str(exc), "legs": []}

        # 6. Execute
        timing.mark("execute")
        exec_result = await self._executor.execute(
            plan, timing=timing, finalize=not (is_roundtrip or bool(intent.owner))
        )
        timing.execute_ms = timing.pop("execute")

        if exec_result.status == "REJECTED":
            return {
                "status": "REJECTED",
                "intent_id": intent.intent_id,
                "legs": [],
                "reason": "Execution preflight rejected; see execution_rejected audit event",
                "timing": timing.to_dict(),
            }

        if exec_result.status == "ALL_FILLED" and not is_roundtrip:
            self._metrics.increment("intent.all_filled", tags={"product": intent.product})
            return {
                "status": "ALL_FILLED",
                "intent_id": intent.intent_id,
                "legs": [self._serialize_leg(lex) for lex in exec_result.legs],
                "execution_time_s": round(exec_result.completed_at - exec_result.started_at, 3),
                "timing": timing.to_dict(),
            }

        # 7. PARTIAL_FILLED — reconcile
        if intent.position_effect != "close":
            await self._store.update_intent_status(intent.intent_id, "ROLLING_BACK")
        timing.mark("reconcile")
        rec_result = await self._reconciler.reconcile(exec_result, timing=timing)
        timing.reconcile_ms = timing.pop("reconcile")

        final_status = rec_result.status  # ROLLED_BACK or ROLLED_BACK_FAILED
        if not intent.owner:
            await self._store.update_intent_status(intent.intent_id, final_status)
        self._metrics.increment("intent.reconciled", tags={"outcome": final_status, "product": intent.product})

        return {
            "status": final_status,
            "intent_id": intent.intent_id,
            "legs": [self._serialize_leg(lex) for lex in exec_result.legs],
            "reconciliation": {
                "status": rec_result.status,
                "legs": [
                    {
                        "leg_id": rec.leg_id,
                        "reverse_side": rec.reverse_side,
                        "compensation_status": rec.compensation_status,
                        "compensation_order_id": rec.compensation_order_id,
                    }
                    for rec in rec_result.legs
                ],
                "residual_exposure_usd": rec_result.residual_exposure_usd,
            },
            "timing": timing.to_dict(),
        }

    @staticmethod
    def _serialize_leg(lex) -> IntentLegResult:
        leg = lex.leg
        return {
            "leg_id": lex.leg_id,
            "venue": leg.venue,
            "instrument_venue_symbol": leg.instrument.venue_symbol,
            "market_type": leg.instrument.market_type,
            "side": leg.side,
            "leverage": leg.leverage,
            "status": lex.status,
            "order_id": lex.order_id,
            "client_order_id": LegOrderManager.client_order_id(lex.leg_id, "original", 0),
            "planned_notional_usd": leg.planned_notional_usd,
            "planned_qty_base": leg.planned_qty_base,
            "planned_qty_native": str(leg.native_qty),
            "quantity_unit": leg.instrument.quantity_unit,
            "contract_type": "inverse"
            if leg.instrument.is_inverse
            else "linear"
            if leg.instrument.market_type == "perp"
            else None,
            "settlement_asset": leg.instrument.settlement_asset.symbol if leg.instrument.settlement_asset else None,
            "position_effect": leg.position_effect,
            "estimated_avg_price": leg.estimated_fill.avg_price,
            "estimated_slippage_pct": leg.estimated_fill.slippage_pct,
            "estimated_fee_usd": leg.estimated_fee_usd,
            "reference_price": leg.reference_price,
            "estimated_spread_pct": leg.estimated_spread_pct,
            "actual_slippage_pct": (
                (lex.avg_price / (leg.reference_price or leg.estimated_fill.avg_price) - 1)
                * (100 if lex.side == "buy" else -100)
            )
            if lex.avg_price
            else None,
            "order_ids": [snapshot.order_id for snapshot in lex.snapshots],
            "filled_amount": lex.filled_amount,
            "filled_qty_native": str(lex.filled_qty_native) if lex.has_known_native_quantity else None,
            "remaining_requested_qty_native": str(max(0, leg.native_qty - lex.filled_qty_native))
            if lex.has_known_native_quantity
            else None,
            "position_before_qty_native": str(leg.position_before_qty_native)
            if leg.position_before_qty_native is not None
            else None,
            "position_after_qty_native": str(lex.position_after_qty_native)
            if lex.position_after_qty_native is not None
            else None,
            "avg_price": lex.avg_price,
            "fee": lex.fee if lex.has_complete_fees else None,
            "has_complete_fees": lex.has_complete_fees,
            "error": lex.error,
        }

    @property
    def registry(self):
        return self._registry

    @property
    def quote_fetcher(self):
        return self._quote_fetcher

    @property
    def exchanges(self):
        return self._exchanges

    @property
    def store(self):
        return self._store

    async def inspect_legacy_order(self, inspection, instrument, order_id=None):
        """Read-only lookup retaining the persisted legacy order identity."""
        from src.exchange.order import OrderRequest

        request = OrderRequest(
            inspection.symbol,
            inspection.side,
            inspection.quantity_native,
            "limit",
            None,
            inspection.client_order_id,
            inspection.product,
            "IOC",
            inspection.reduce_only,
        )
        exchange = self._exchanges[instrument.venue]
        if exchange.network_type != instrument.network:
            raise ValueError("legacy order network differs from configured adapter")
        return await exchange.fetch_order_snapshot(request, instrument, order_id)

    async def get_position(self, owner: str, task_id: str, instrument) -> dict | None:
        from .inventory import execution_resource_key

        key = execution_resource_key(self._exchanges[instrument.venue], instrument)
        row = await self._store.get_execution_inventory(key)
        return row if row and (row["owner"], row["task_id"]) == (owner, task_id) else None

    async def _saved_executions(self, intent_id):
        from .executor import LegExecution

        executions = []
        for row in await self._store.get_legs_for_intent(intent_id):
            if not row.execution_context_json:
                continue
            planned = deserialize_leg_context(row.execution_context_json)
            lex = LegExecution(
                planned, row.leg_id, row.status, planned.side, order_id=row.order_id, error=row.error_msg
            )
            orders = await self._store.get_orders_for_leg(row.leg_id, "original")
            lex.snapshots = [
                LegOrderManager.snapshot_from_json(order.snapshot_json) for order in orders if order.snapshot_json
            ]
            Executor._aggregate(lex)
            if any(order.status == "UNKNOWN" for order in orders):
                lex.status = "UNKNOWN"
            executions.append(lex)
        return executions

    async def _finish_result(self, intent, result):
        result.update(
            schema_version=intent.schema_version, owner=intent.owner, task_id=intent.task_id, run_id=intent.run_id
        )
        executions = await self._saved_executions(intent.intent_id)
        if intent.owner:
            await self._inventory.finish(intent, executions, result)
        else:
            await self._store.finish_execution(intent.intent_id, result, [])

    async def query(self, intent_id: str) -> IntentResult | None:
        """Read saved execution facts without refreshing, trading or unblocking."""
        row = await self._store.get_intent(intent_id)
        if row is None:
            return None
        result = await self._store.get_execution_result(intent_id)
        if result is not None:
            result["status"] = row.status
            if row.status in TERMINAL_STATES and not result.get("completed_at"):
                result["completed_at"] = self._completion_time(row.updated_at)
            return result
        legs = [self._serialize_leg(lex) for lex in await self._saved_executions(intent_id)]
        result = {"intent_id": intent_id, "status": row.status, "legs": legs}
        if row.status in TERMINAL_STATES:
            result["completed_at"] = self._completion_time(row.updated_at)
        return result

    @staticmethod
    def _completion_time(value: str) -> str:
        timestamp = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=datetime.timezone.utc)
        return timestamp.astimezone(datetime.timezone.utc).isoformat()

    async def refresh_instruments(self) -> None:
        """Force re-fetch all instruments from exchanges and overwrite cache."""
        await self._registry.refresh(self._exchanges)

    async def _restore_execution(self, row):
        from .executor import LegExecution

        if not row.execution_context_json:
            raise ValueError(f"{row.leg_id}: legacy leg lacks execution context")
        planned = deserialize_leg_context(row.execution_context_json)
        exchange = self._exchanges.get(planned.venue)
        if exchange is None or exchange.network_type != planned.instrument.network:
            raise ValueError(f"{row.leg_id}: persisted network or venue differs from configured adapter")
        if planned.resource_key:
            from .inventory import execution_resource_key

            if execution_resource_key(exchange, planned.instrument) != planned.resource_key:
                raise ValueError(f"{row.leg_id}: persisted account differs from configured adapter")
        markets = await exchange.list_markets()
        current = next((inst for inst in markets if inst.instrument_key == planned.instrument.instrument_key), None)
        version = json.loads(row.execution_context_json).get("schema_version", 1)
        if current is None and (markets or (version == 1 and planned.instrument.market_type == "perp")):
            raise ValueError(f"{row.leg_id}: persisted instrument is no longer available")
        if current is not None:
            if version == 1:
                if current.is_inverse or current.contract_size != 1:
                    raise ValueError(f"{row.leg_id}: legacy contract quantity cannot be established")
                planned.instrument = current
            elif any(
                getattr(current, name) != getattr(planned.instrument, name)
                for name in (
                    "contract_size",
                    "is_inverse",
                    "settlement_asset",
                    "quantity_unit",
                    "qty_step",
                    "price_step",
                )
            ):
                raise ValueError(f"{row.leg_id}: persisted contract specification differs from current market")
        if not exchange.order_capabilities(planned.instrument).has_client_order_id:
            raise ValueError(f"{row.leg_id}: persisted contract is unsupported by this adapter")
        return LegExecution(
            planned,
            row.leg_id,
            row.status,
            planned.side,
            row.order_id,
            row.filled_amount or 0,
            row.avg_price,
            row.fee_usd or 0,
            filled_qty_native=float(row.filled_qty_native)
            if row.filled_qty_native is not None
            else (
                row.filled_amount or 0
                if not planned.instrument.is_inverse and planned.instrument.contract_size == 1
                else 0
            ),
        )

    async def recover(self, intent_id: str) -> dict:
        """Settle interrupted orders; never retry or unblock a terminal intent."""
        from .executor import ExecutionResult
        from .intent import Intent

        async with self._store.execution_lock():
            row = await self._store.get_intent(intent_id)
            if row is None:
                raise ValueError(f"Intent {intent_id} does not exist")
            intent = Intent(**json.loads(row.raw_intent_json))
            if row.status in TERMINAL_STATES:
                result = await self.query(intent_id)
                if intent.owner and await self._store.get_execution_result(intent_id) is None:
                    await self._finish_result(intent, result)
                result["reason"] = "Terminal intents are not retried"
                return result
            legs = await self._store.get_legs_for_intent(intent_id)
            if not legs:
                result = {
                    "intent_id": intent_id,
                    "status": "REJECTED",
                    "reason": "No orders were persisted",
                    "legs": [],
                }
                await self._finish_result(intent, result)
                return result
            try:
                executions = [await self._restore_execution(leg) for leg in legs]
            except (ValueError, TypeError, KeyError) as exc:
                await self._store.update_intent_status(intent_id, BLOCKING_STATE)
                await self._store.append_event(intent_id, "recovery_blocked", {"reason": str(exc)})
                return {"intent_id": intent_id, "status": BLOCKING_STATE, "reason": str(exc)}
            if intent.position_effect != "close":
                await self._store.update_intent_status(intent_id, "ROLLING_BACK")
            result = await self._reconciler.reconcile(
                ExecutionResult("PARTIAL_FILLED", executions, time.monotonic(), time.monotonic(), intent)
            )
            if not intent.owner:
                await self._store.update_intent_status(intent_id, result.status)
            response = {
                "intent_id": intent_id,
                "status": result.status,
                "legs": [self._serialize_leg(lex) for lex in executions],
                "residual_exposure_usd": result.residual_exposure_usd,
            }
            await self._finish_result(intent, response)
            return response

    async def refresh_status(self, intent_id: str) -> dict:
        """Explicit GET-only refresh; no cancel, resend, compensation, or unblock."""
        async with self._store.execution_lock():
            return await self._refresh_status(intent_id)

    async def _refresh_status(self, intent_id: str) -> dict:
        from .leg_context import get_leg_fill_qty

        row = await self._store.get_intent(intent_id)
        if row is None:
            raise ValueError(f"Intent {intent_id} does not exist")
        observations = []
        for leg_row in await self._store.get_legs_for_intent(intent_id):
            lex = await self._restore_execution(leg_row)
            exchange = self._exchanges[lex.leg.venue]
            manager = LegOrderManager(exchange, self._store, lex.leg.instrument, use_websocket=False)
            signed_total = 0.0
            has_unknown = False
            for order in await self._store.get_orders_for_leg(lex.leg_id):
                request = manager.request_from_json(order.request_json)
                if order.status == "PENDING_SEND":
                    snapshot = await manager.confirm(order, time.monotonic())
                else:
                    previous = manager.snapshot_from_json(order.snapshot_json) if order.snapshot_json else None
                    snapshot = await exchange.fetch_order_snapshot(
                        request, lex.leg.instrument, previous.order_id if previous else None
                    )
                    await manager._record(order, snapshot)
                has_unknown |= not manager._is_confirmed(snapshot)
                native = get_leg_fill_qty(snapshot, lex.leg.instrument)
                signed_total += (1 if request.side == "buy" else -1) * (native or 0)
                if lex.leg.instrument.market_type == "spot":
                    signed_total -= sum(
                        float(fee.get("cost") or 0)
                        for fee in snapshot.fees
                        if fee.get("currency") == lex.leg.instrument.base.symbol
                    )
                    if native and snapshot.fee_usd is None and lex.leg.owner:
                        has_unknown = True
                if order.purpose == "original":
                    lex.snapshots.append(snapshot)
            Executor._aggregate(lex)
            error = None
            if lex.leg.position_before_qty_native is not None:
                expected = lex.leg.position_before_qty_native + signed_total
                try:
                    position = await validate_leg_position(exchange, lex.leg, expected_qty_native=expected)
                    lex.position_after_qty_native = position.qty_native
                except (ValueError, TimeoutError) as exc:
                    error = str(exc)
            if lex.leg.spot_balance_before is not None:
                from .inventory import fresh_spot_balance

                try:
                    total, _ = await fresh_spot_balance(exchange, lex.leg.instrument)
                    if abs(total - lex.leg.spot_balance_before - signed_total) > 1e-10:
                        raise ValueError("spot position_drift during refresh")
                except (ValueError, TimeoutError) as exc:
                    error = str(exc)
            await self._store.update_leg(
                lex.leg_id,
                filled_qty_native=str(lex.filled_qty_native) if lex.has_known_native_quantity else None,
                filled_amount=lex.filled_amount,
                avg_price=lex.avg_price,
            )
            observation = self._serialize_leg(lex)
            observation.update(has_unknown_orders=has_unknown, position_check_error=error)
            observations.append(observation)
        return {"intent_id": intent_id, "status": row.status, "legs": observations, "orders_sent": False}

    async def acknowledge(self, intent_id: str) -> dict:
        """Manually unblock only after order and position facts can be verified."""
        async with self._store.execution_lock():
            row = await self._store.get_intent(intent_id)
            if row is None or row.status != BLOCKING_STATE:
                raise ValueError(f"{intent_id}: acknowledgement requires {BLOCKING_STATE}")
            status = await self._refresh_status(intent_id)
            if any(leg["has_unknown_orders"] or leg["position_check_error"] for leg in status["legs"]):
                raise ValueError(f"{intent_id}: orders or positions are unresolved; manual correction is required")
            from .intent import Intent

            intent = Intent(**json.loads(row.raw_intent_json))
            resolved = {**status, "status": "RESOLVED_MANUAL"}
            await self._finish_result(intent, resolved)
            await self._store.append_event(intent_id, "manual_acknowledgement", {"facts_verified": True})
            return resolved

    async def smoke_roundtrip(self, instrument, notional_cap: float) -> dict:
        """A bounded Demo open and protected compensation on the durable pipeline."""
        from math import isfinite

        from src.market.instrument import NetworkType

        from .intent import Intent

        if instrument.venue != "binance" or instrument.network is not NetworkType.TESTNET:
            raise ValueError("Binance smoke orders require the Demo network")
        if not isfinite(notional_cap) or notional_cap <= 0:
            raise ValueError("smoke notional cap must be positive and finite")
        exchange = self._exchanges[instrument.venue]
        async with self._store.execution_lock():
            if instrument.market_type == "perp":
                position = await exchange.fetch_order_position(instrument)
                if position.qty_native != 0:
                    raise ValueError("smoke requires an initially flat contract position")
            if await exchange.fetch_open_orders(instrument.venue_symbol, params=exchange.account_params(instrument)):
                raise ValueError("smoke requires no pre-existing orders on the selected instrument")
            quote = await self._quote_fetcher.fetch(instrument, enrich_funding=False, enrich_statistics=False)
            qty = instrument.native_qty_from_notional(notional_cap, quote.mid_price * 1.005)
            if qty < instrument.min_qty or instrument.quote_notional(qty, quote.bid_price) < instrument.min_notional:
                return {"status": "SKIPPED", "orders_sent": False, "reason": "venue minimum exceeds notional cap"}
            intent = Intent(
                intent_id="",
                base=instrument.base.symbol,
                quote_preference=[instrument.quote.symbol],
                product=instrument.market_type,
                side="buy",
                order_type="market",
                total_notional_usd=notional_cap,
                split={instrument.venue: 1.0},
                quantity_native=qty,
                contract_type=("inverse" if instrument.is_inverse else "linear")
                if instrument.market_type == "perp"
                else None,
                settlement_asset=instrument.settlement_asset.symbol if instrument.settlement_asset else None,
            )
            result = await self._submit(intent, False, None, is_roundtrip=True)
            did_fill = any(float(leg.get("filled_qty_native") or 0) > 0 for leg in result.get("legs", []))
            return {
                **result,
                "status": "CLOSED" if result["status"] == "ROLLED_BACK" and did_fill else result["status"],
                "orders_sent": bool(result.get("legs")),
            }

    async def close(self) -> None:
        """Close exchange connections, orderbook cache, and persistence store."""
        for exc in self._exchanges.values():
            with contextlib.suppress(Exception):
                await exc.close()
        with contextlib.suppress(Exception):
            await self._quote_fetcher.close()
        if isinstance(self._store, object) and hasattr(self._store, "close"):
            await self._store.close()
