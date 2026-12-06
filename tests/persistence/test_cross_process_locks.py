"""Execution and task locks must exclude other processes and die with their holder.

The lock files use flock, so the operating system releases them when a process is killed.
These tests check that on the local filesystem; they say nothing about network filesystems.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from pathlib import Path

import pytest

from src.persistence.store import PersistenceStore

ROOT = Path(__file__).resolve().parents[2]
CHILD_TIMEOUT_SECONDS = 60


def start_holder(mode: str, database: Path, *, hold_seconds: float, delay: float = 0.0) -> subprocess.Popen:
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "tests.persistence.lock_holder",
            mode,
            str(database),
            str(time.time() + delay),
            str(hold_seconds),
        ],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


async def outcome(child: subprocess.Popen) -> str:
    line = await asyncio.wait_for(asyncio.to_thread(child.stdout.readline), CHILD_TIMEOUT_SECONDS)
    return line.strip() or f"no output: {child.stderr.read()[-2000:]}"


@pytest.fixture
async def ledger(tmp_path):
    database = tmp_path / "ledger.db"
    store = PersistenceStore(database, tmp_path / "jsonl")
    await store.initialize()
    yield database, store
    await store.close()


@pytest.fixture
def children():
    started: list[subprocess.Popen] = []
    yield started
    for child in started:
        if child.poll() is None:
            child.kill()
        child.wait()


async def test_execution_lock_excludes_another_process(ledger, children):
    database, store = ledger
    holder = start_holder("execution", database, hold_seconds=CHILD_TIMEOUT_SECONDS)
    children.append(holder)
    assert await outcome(holder) == "LOCKED"

    with pytest.raises(BlockingIOError, match="Another process is executing or recovering"):
        async with store.execution_lock():
            pass


async def test_execution_lock_is_released_when_the_holder_is_killed(ledger, children):
    database, store = ledger
    holder = start_holder("execution", database, hold_seconds=CHILD_TIMEOUT_SECONDS)
    children.append(holder)
    assert await outcome(holder) == "LOCKED"

    holder.kill()
    holder.wait()

    async with store.execution_lock():
        pass


async def test_task_lock_excludes_the_same_task_in_another_process_only(ledger, children):
    database, store = ledger
    holder = start_holder("task", database, hold_seconds=CHILD_TIMEOUT_SECONDS)
    children.append(holder)
    assert await outcome(holder) == "LOCKED"

    with pytest.raises(RuntimeError, match="already running"):
        async with store.task_lock("quant", "same"):
            pass
    async with store.task_lock("quant", "other"):
        pass


async def test_task_lock_is_released_when_the_holder_is_killed(ledger, children):
    database, store = ledger
    holder = start_holder("task", database, hold_seconds=CHILD_TIMEOUT_SECONDS)
    children.append(holder)
    assert await outcome(holder) == "LOCKED"

    holder.kill()
    holder.wait()

    async with store.task_lock("quant", "same"):
        pass


@pytest.mark.parametrize("mode", ["execution", "task"])
async def test_exactly_one_of_several_racing_processes_takes_the_lock(ledger, children, mode):
    database, _ = ledger
    racers = [start_holder(mode, database, hold_seconds=5.0, delay=4.0) for _ in range(6)]
    children.extend(racers)

    results = [await outcome(racer) for racer in racers]

    assert results.count("LOCKED") == 1, results
    assert results.count("BUSY") == len(racers) - 1, results
