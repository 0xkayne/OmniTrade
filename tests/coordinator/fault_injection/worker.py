"""Child process: submit the scenario intent and die at the requested checkpoint.

Run as ``python -m tests.coordinator.fault_injection.worker DB VENUE_STATE CHECKPOINT``.
Exit code 137 means the checkpoint was reached; 0 means the intent finished before it.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from tests.coordinator.conftest import make_intent
from tests.coordinator.fault_injection.stack import INTENT_ID, build_stack


async def submit(database: Path, venue_state: Path, checkpoint: str) -> None:
    stack = await build_stack(database, venue_state, checkpoint)
    try:
        await stack.orchestrator.submit(make_intent(intent_id=INTENT_ID, split={"binance": 1.0}))
    finally:
        await stack.close()


if __name__ == "__main__":
    database, venue_state, checkpoint = sys.argv[1:4]
    asyncio.run(submit(Path(database), Path(venue_state), checkpoint))
