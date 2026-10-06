"""Durable execution ownership, results and cross-process admission state."""

import json
import time
from collections.abc import Sequence
from typing import TypedDict

from .transactions import serialized_store_operation


class InventoryRow(TypedDict, total=False):
    resource_key: str
    venue: str
    market_type: str
    owner: str
    task_id: str
    qty_native: str
    dust_qty_native: str
    cost_usd: str
    dust_cost_usd: str
    updated_at: float
    pending_intent_id: str | None
    uncertain: bool
    external_baseline: str


class ExecutionPnlRow(TypedDict):
    client_order_id: str
    trade_id: str
    pnl_usd: str


class ExecutionStoreMixin:
    """Execution helpers share the caller's database and execution lock."""

    @serialized_store_operation
    async def initialize_execution_state(self) -> None:
        for sql in (
            "CREATE TABLE IF NOT EXISTS execution_inventory (resource_key TEXT PRIMARY KEY, data_json TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS execution_results (intent_id TEXT PRIMARY KEY, result_json TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS execution_admissions (admitted_at REAL NOT NULL)",
            "CREATE TABLE IF NOT EXISTS task_states (owner TEXT NOT NULL, task_id TEXT NOT NULL, state_json TEXT NOT NULL, PRIMARY KEY(owner,task_id))",
        ):
            await self._db.execute(sql)
        await self._commit()

    @serialized_store_operation
    async def get_execution_inventory(self, resource_key: str) -> InventoryRow | None:
        cursor = await self._db.execute(
            "SELECT data_json FROM execution_inventory WHERE resource_key=?", (resource_key,)
        )
        row = await cursor.fetchone()
        return json.loads(row[0]) if row else None

    @serialized_store_operation
    async def reserve_execution_inventory(self, entries: list[InventoryRow]) -> None:
        """Called only inside execution_lock; validate the full set before writing."""
        for entry in entries:
            saved = await self.get_execution_inventory(entry["resource_key"])
            if (
                saved
                and (saved["owner"], saved["task_id"]) != (entry["owner"], entry["task_id"])
                and (
                    float(saved["qty_native"])
                    or float(saved["dust_qty_native"])
                    or saved.get("uncertain")
                    or saved.get("pending_intent_id")
                )
            ):
                raise ValueError(f"{entry['resource_key']}: position belongs to {saved['owner']}/{saved['task_id']}")
        for entry in entries:
            await self._db.execute(
                "INSERT OR REPLACE INTO execution_inventory VALUES (?,?)", (entry["resource_key"], json.dumps(entry))
            )
        await self._commit()

    @serialized_store_operation
    async def finish_execution(
        self,
        intent_id: str,
        result: dict,
        inventories: list[InventoryRow],
        fill_pnls: Sequence[ExecutionPnlRow] = (),
    ) -> None:
        """Commit inventory, replay result and terminal status atomically."""
        async with self.transaction():
            for fill in fill_pnls:
                await self._db.execute(
                    "UPDATE order_fills SET realized_pnl_usd=?,realized_pnl_settlement=? "
                    "WHERE client_order_id=? AND trade_id=?",
                    (fill["pnl_usd"], fill["pnl_usd"], fill["client_order_id"], fill["trade_id"]),
                )
            for entry in inventories:
                await self._db.execute(
                    "INSERT OR REPLACE INTO execution_inventory VALUES (?,?)",
                    (entry["resource_key"], json.dumps(entry)),
                )
            # Preflight can reserve ownership without creating execution legs.
            # Release only this request's pending marker in the same publication;
            # physical inventory, cost, dust and owner facts stay intact.
            await self.release_empty_execution_claims(intent_id)
            await self._db.execute(
                "UPDATE intents SET status=?, updated_at=COALESCE(?,strftime('%Y-%m-%dT%H:%M:%fZ','now')) "
                "WHERE intent_id=?",
                (result["status"], result.get("completed_at"), intent_id),
            )
            cursor = await self._db.execute("SELECT updated_at FROM intents WHERE intent_id=?", (intent_id,))
            row = await cursor.fetchone()
            result["completed_at"] = row["updated_at"]
            await self._db.execute(
                "INSERT OR REPLACE INTO execution_results VALUES (?,?)", (intent_id, json.dumps(result))
            )
        await self.append_event(intent_id, "execution_finalized", {"status": result["status"]})

    @serialized_store_operation
    async def release_empty_execution_claims(self, intent_id: str) -> None:
        """Release a finished request marker without releasing its physical holdings."""
        cursor = await self._db.execute("SELECT resource_key,data_json FROM execution_inventory")
        for row in await cursor.fetchall():
            entry = json.loads(row["data_json"])
            if entry.get("pending_intent_id") == intent_id:
                entry["pending_intent_id"] = None
                await self._db.execute(
                    "UPDATE execution_inventory SET data_json=? WHERE resource_key=?",
                    (json.dumps(entry), row["resource_key"]),
                )
        await self._commit()

    @serialized_store_operation
    async def get_execution_result(self, intent_id: str) -> dict | None:
        cursor = await self._db.execute("SELECT result_json FROM execution_results WHERE intent_id=?", (intent_id,))
        row = await cursor.fetchone()
        return json.loads(row[0]) if row else None

    @serialized_store_operation
    async def record_execution_admission(self, maximum: int, window: float, *, reserve: bool = True) -> bool:
        now = time.time()
        cursor = await self._db.execute(
            "SELECT COUNT(*) FROM execution_admissions WHERE admitted_at > ?", (now - window,)
        )
        allowed = (await cursor.fetchone())[0] < maximum
        if reserve:
            await self._db.execute("DELETE FROM execution_admissions WHERE admitted_at <= ?", (now - window,))
            if allowed:
                await self._db.execute("INSERT INTO execution_admissions VALUES (?)", (now,))
            await self._commit()
        return allowed

    @serialized_store_operation
    async def get_task_state(self, owner: str, task_id: str) -> dict | None:
        cursor = await self._db.execute(
            "SELECT state_json FROM task_states WHERE owner=? AND task_id=?", (owner, task_id)
        )
        row = await cursor.fetchone()
        return json.loads(row[0]) if row else None

    @serialized_store_operation
    async def save_task_state(self, owner: str, task_id: str, state: dict) -> None:
        await self._db.execute("INSERT OR REPLACE INTO task_states VALUES (?,?,?)", (owner, task_id, json.dumps(state)))
        await self._commit()

    @serialized_store_operation
    async def legacy_arbitrage_blocker(
        self,
        *,
        incoming_intent_id: str | None = None,
        incoming_owner: str | None = None,
        incoming_task_id: str | None = None,
    ) -> str | None:
        blockers = await self.list_execution_blocking_arbitrage_cycles(
            incoming_intent_id=incoming_intent_id,
            incoming_owner=incoming_owner,
            incoming_task_id=incoming_task_id,
        )
        if not blockers:
            return None
        row = blockers[0]
        return f"arbitrage cycle {row['cycle_id']} ({row['status']}) requires recovery"

    @serialized_store_operation
    async def list_execution_blocking_arbitrage_cycles(
        self,
        *,
        incoming_intent_id: str | None = None,
        incoming_owner: str | None = None,
        incoming_task_id: str | None = None,
    ) -> list[dict]:
        """Read blockers; only the exact initial admission may precede its linked Intent."""
        cursor = await self._db.execute(
            "SELECT * FROM arbitrage_cycles WHERE status NOT IN ('CLOSED','REJECTED') ORDER BY created_at"
        )
        blockers = []
        for row in await cursor.fetchall():
            try:
                context = json.loads(row["execution_context_json"] or "{}")
            except (json.JSONDecodeError, TypeError):
                context = {}
            if not isinstance(context, dict):
                context = {}
            if context.get("managed_by") == "coordinator" and row["status"] in (
                "DETECTED",
                "PRECHECKED",
                "OPENING",
                "OPEN",
                "CLOSING",
            ):
                intent_key = "close_intent_id" if row["status"] == "CLOSING" else "open_intent_id"
                linked_id = context.get(intent_key)
                owner, task_id = context.get("owner"), context.get("task_id")
                if all(isinstance(value, str) and value for value in (linked_id, owner, task_id)):
                    linked = await self.get_intent(linked_id)
                    if linked is not None:
                        try:
                            raw = json.loads(linked.raw_intent_json)
                        except (json.JSONDecodeError, TypeError):
                            raw = {}
                        if isinstance(raw, dict) and (raw.get("owner"), raw.get("task_id")) == (owner, task_id):
                            continue
                    elif row["status"] != "OPEN" and (incoming_intent_id, incoming_owner, incoming_task_id) == (
                        linked_id,
                        owner,
                        task_id,
                    ):
                        # L3 saves its phase before L2 inserts PENDING. This exception
                        # admits only that request, never an unrelated caller or a read.
                        continue
            blockers.append(dict(row))
        return blockers
