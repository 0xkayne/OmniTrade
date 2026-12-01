"""Child process that takes a database lock, reports the outcome, and optionally holds it.

Run as ``python -m tests.persistence.lock_holder MODE DB START_AT HOLD_SECONDS`` where MODE is
``execution`` or ``task``. It waits until the epoch time START_AT so several children can
contend together, then prints LOCKED or BUSY on one line.
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

from src.persistence.store import PersistenceStore


async def hold(mode: str, database: Path, start_at: float, hold_seconds: float) -> None:
    store = PersistenceStore(database, database.parent / "jsonl")
    await store.initialize()
    try:
        await asyncio.sleep(max(0.0, start_at - time.time()))
        lock = store.execution_lock() if mode == "execution" else store.task_lock("quant", "same")
        try:
            async with lock:
                print("LOCKED", flush=True)
                await asyncio.sleep(hold_seconds)
        except (BlockingIOError, RuntimeError):
            print("BUSY", flush=True)
    finally:
        await store.close()


if __name__ == "__main__":
    mode, database, start_at, hold_seconds = sys.argv[1:5]
    asyncio.run(hold(mode, Path(database), float(start_at), float(hold_seconds)))
