"""Process-level crash recovery: a real worker is killed at a named checkpoint and a fresh
process must settle the intent without resending and without losing a venue fill.

The venue outlives the worker, as a real exchange does. Each scenario runs the worker in a
subprocess, so a checkpoint skips every ``finally`` block and every unflushed buffer.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

from src.coordinator.state_machine import BLOCKING_STATE, TERMINAL_STATES
from tests.coordinator.conftest import make_intent
from tests.coordinator.fault_injection.stack import INTENT_ID, build_stack, seed_venue
from tests.coordinator.fault_injection.venue import CRASH_EXIT_CODE, DurableVenue

ROOT = Path(__file__).resolve().parents[3]

# checkpoint -> (venue orders after recovery, recovery sends allowed, final status)
#
# An order the venue confirmed as filled is reversed by recovery: interrupted openings
# restore the pre-send baseline (base-execution-reliability.md, "持久化与恢复"). An order
# whose venue outcome cannot be found blocks instead of claiming zero exposure.
#
# after_venue_accept: recovery confirms the fill, then reverses it (2 orders, 1 reversal).
# after_venue_ack_recorded: the order is still open and unfilled, so recovery cancels it and
# no reversal is needed. The venue cancels in MockExchange without a fill race.
CRASH_SCENARIOS = {
    "after_pending_send_row": (0, 0, "ROLLED_BACK"),
    "before_venue_accept": (0, 0, BLOCKING_STATE),
    "after_venue_accept": (2, 1, "ROLLED_BACK"),
    "after_venue_ack_recorded": (1, 0, "ROLLED_BACK"),
}


def net_btc_exposure(orders: list[dict]) -> float:
    return sum(
        (float(order["filled"]) if order["side"] == "buy" else -float(order["filled"]))
        for order in orders
        if order["symbol"] == "BTCUSDT"
    )


def run_worker(database: Path, venue_state: Path, checkpoint: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "tests.coordinator.fault_injection.worker", str(database), str(venue_state), checkpoint],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.fixture
def ledger(tmp_path):
    database = tmp_path / "ledger.db"
    venue_state = tmp_path / "venue.json"
    seed_venue(venue_state)
    return database, venue_state


@pytest.mark.parametrize("checkpoint", list(CRASH_SCENARIOS))
async def test_recovery_after_worker_crash_settles_without_duplicate_orders(ledger, checkpoint):
    database, venue_state = ledger
    expected_orders, expected_sends, expected_status = CRASH_SCENARIOS[checkpoint]

    child = await asyncio.to_thread(run_worker, database, venue_state, checkpoint)
    assert child.returncode == CRASH_EXIT_CODE, child.stderr[-2000:]

    stack = await build_stack(database, venue_state)
    try:
        first = await stack.orchestrator.recover(INTENT_ID)
        second = await stack.orchestrator.recover(INTENT_ID)
        orders = DurableVenue(venue_state).venue_orders()
    finally:
        await stack.close()

    sends = stack.venue.create_order_calls
    assert len(sends) == expected_sends
    assert all(send["side"] == "sell" for send in sends), "recovery may only reverse the opening"
    assert len(orders) == expected_orders
    assert len({order["clientOrderId"] for order in orders}) == len(orders), "a client order ID was reused"
    assert first["status"] == expected_status
    assert second["status"] == first["status"]
    assert first["status"] in TERMINAL_STATES | {BLOCKING_STATE}
    assert net_btc_exposure(orders) == pytest.approx(0.0)


async def test_unknown_venue_outcome_blocks_new_intents_after_crash(ledger):
    database, venue_state = ledger
    child = await asyncio.to_thread(run_worker, database, venue_state, "before_venue_accept")
    assert child.returncode == CRASH_EXIT_CODE, child.stderr[-2000:]

    stack = await build_stack(database, venue_state)
    try:
        await stack.orchestrator.recover(INTENT_ID)
        follow_up = await stack.orchestrator.submit(make_intent(intent_id="after-crash", split={"binance": 1.0}))
    finally:
        await stack.close()

    assert follow_up["status"] == "REJECTED"
    assert stack.venue.create_order_calls == []


async def test_clean_worker_run_leaves_nothing_to_recover(ledger):
    database, venue_state = ledger
    child = await asyncio.to_thread(run_worker, database, venue_state, "none")
    assert child.returncode == 0, child.stderr[-2000:]
    assert len(DurableVenue(venue_state).venue_orders()) == 1

    stack = await build_stack(database, venue_state)
    try:
        result = await stack.orchestrator.recover(INTENT_ID)
    finally:
        await stack.close()

    assert result["status"] == "ALL_FILLED"
    assert stack.venue.create_order_calls == []
