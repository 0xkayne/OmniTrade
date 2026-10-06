"""Execution publication cannot be committed by unrelated work on the same store."""

import asyncio

import pytest

from src.coordinator.intent import Intent
from src.persistence.store import PersistenceStore


async def test_unrelated_task_write_cannot_commit_partial_execution(tmp_path, monkeypatch):
    store = PersistenceStore(tmp_path / "atomic.db", tmp_path / "logs")
    await store.initialize()
    try:
        intent = Intent("atomic", "BTC", ["USDT"], "spot", "buy", "market", 500, {"binance": 1})
        await store.create_intent(intent, status="EXECUTING")
        staged = asyncio.Event()
        resume = asyncio.Event()
        execute = store._db.execute

        async def fail_after_inventory(sql, parameters=()):
            if sql.startswith("INSERT OR REPLACE INTO execution_inventory"):
                result = await execute(sql, parameters)
                staged.set()
                await resume.wait()
                return result
            if sql.startswith("UPDATE intents SET status=?"):
                raise RuntimeError("interrupted publication")
            return await execute(sql, parameters)

        monkeypatch.setattr(store._db, "execute", fail_after_inventory)
        publication = asyncio.create_task(
            store.finish_execution("atomic", {"status": "ALL_FILLED"}, [{"resource_key": "resource"}])
        )
        await asyncio.wait_for(staged.wait(), 1)
        unrelated = asyncio.create_task(store.save_task_state("quant", "task", {"bar": 1}))
        try:
            await asyncio.wait_for(asyncio.shield(unrelated), 0.05)
        except asyncio.TimeoutError:
            pass  # The independent operation must wait for the publication to roll back.
        finally:
            resume.set()
        with pytest.raises(RuntimeError, match="interrupted publication"):
            await publication
        await unrelated
        assert await store.get_execution_inventory("resource") is None
        assert await store.get_execution_result("atomic") is None
        assert (await store.get_intent("atomic")).status == "EXECUTING"
        assert await store.get_task_state("quant", "task") == {"bar": 1}
    finally:
        await store.close()


async def test_transaction_defers_inner_commits_and_rolls_back_nested_scope(tmp_path):
    store = PersistenceStore(tmp_path / "transactions.db", tmp_path / "logs")
    observer = PersistenceStore(tmp_path / "transactions.db", tmp_path / "logs")
    await store.initialize()
    await observer.initialize()
    try:
        async with store.transaction():
            await store.save_task_state("quant", "outer", {"bar": 1})
            with pytest.raises(ValueError, match="abort inner"):
                async with store.transaction():
                    await store.save_task_state("quant", "inner", {"bar": 2})
                    raise ValueError("abort inner")
            assert await store.get_task_state("quant", "inner") is None
            assert await observer.get_task_state("quant", "outer") is None
        assert await observer.get_task_state("quant", "outer") == {"bar": 1}
        assert await observer.get_task_state("quant", "inner") is None
        with pytest.raises(ValueError, match="abort outer"):
            async with store.transaction():
                await store.save_task_state("quant", "outer", {"bar": 3})
                raise ValueError("abort outer")
        assert await observer.get_task_state("quant", "outer") == {"bar": 1}
    finally:
        await store.close()
        await observer.close()


async def test_transaction_cancellation_rolls_back_and_releases_connection(tmp_path):
    store = PersistenceStore(tmp_path / "cancel.db", tmp_path / "logs")
    await store.initialize()
    ready = asyncio.Event()

    async def interrupted():
        async with store.transaction():
            await store.save_task_state("quant", "interrupted", {"bar": 1})
            ready.set()
            await asyncio.Event().wait()

    try:
        task = asyncio.create_task(interrupted())
        await asyncio.wait_for(ready.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await store.get_task_state("quant", "interrupted") is None
        await store.save_task_state("quant", "next", {"bar": 2})
        assert await store.get_task_state("quant", "next") == {"bar": 2}
    finally:
        await store.close()


@pytest.mark.parametrize("quantity,dust", [("0", "0"), ("1", "0.01")])
async def test_terminal_publication_releases_request_marker_before_audit(tmp_path, monkeypatch, quantity, dust):
    store = PersistenceStore(tmp_path / "claim-publication.db", tmp_path / "audit")
    await store.initialize()
    intent = Intent("preflight", "BTC", ["USDT"], "spot", "buy", "market", 500, {"binance": 1})
    entry = {
        "resource_key": "owned-spot",
        "owner": "quant",
        "task_id": "original",
        "qty_native": quantity,
        "cost_usd": "100",
        "dust_qty_native": dust,
        "dust_cost_usd": "1",
        "pending_intent_id": intent.intent_id,
    }
    try:
        await store.create_intent(intent, status="VALIDATED")
        await store.reserve_execution_inventory([entry])

        async def audit_failure(*args):
            raise OSError("audit volume unavailable after publication")

        monkeypatch.setattr(store, "append_event", audit_failure)
        with pytest.raises(OSError, match="audit volume"):
            await store.finish_execution(intent.intent_id, {"status": "REJECTED", "legs": []}, [])
        assert (await store.get_intent(intent.intent_id)).status == "REJECTED"
        assert (await store.get_execution_result(intent.intent_id))["status"] == "REJECTED"
        saved = await store.get_execution_inventory(entry["resource_key"])
        assert saved == entry | {"pending_intent_id": None}
        contender = saved | {"task_id": "other"}
        if float(quantity) or float(dust):
            with pytest.raises(ValueError, match="belongs to"):
                await store.reserve_execution_inventory([contender])
        else:
            await store.reserve_execution_inventory([contender])
    finally:
        await store.close()
