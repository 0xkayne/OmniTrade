"""Ledger backup is a consistent snapshot, and restoring never replaces or unblocks a ledger."""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from src.persistence.backup import (
    create_ledger_from_backup,
    get_ledger_integrity,
    get_ledger_row_counts,
    save_ledger_backup,
)
from src.persistence.store import PersistenceStore
from tests.coordinator.conftest import make_intent


@pytest.fixture
async def live_ledger(tmp_path):
    store = PersistenceStore(tmp_path / "ledger.db", tmp_path / "jsonl")
    await store.initialize()
    yield store
    await store.close()


async def add_leg(store: PersistenceStore, intent_id: str) -> str:
    return await store.create_leg(
        intent_id=intent_id,
        venue="binance",
        instrument_venue_symbol="BTCUSDT",
        instrument_base="BTC",
        instrument_quote="USDT",
        instrument_market_type="spot",
    )


async def test_backup_of_a_live_ledger_is_a_verified_single_file(live_ledger, tmp_path):
    intent = make_intent()
    await live_ledger.create_intent(intent)
    await add_leg(live_ledger, intent.intent_id)
    backup = tmp_path / "backups" / "ledger.bak"

    counts = save_ledger_backup(tmp_path / "ledger.db", backup)

    assert counts["intents"] == 1
    assert counts["legs"] == 1
    assert get_ledger_integrity(backup) == []
    assert get_ledger_row_counts(backup) == counts
    assert sorted(path.name for path in backup.parent.iterdir()) == ["ledger.bak"]
    with closing(sqlite3.connect(backup)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"


async def test_backup_neither_creates_a_ledger_nor_overwrites_a_backup(live_ledger, tmp_path):
    missing = tmp_path / "other.db"
    with pytest.raises(FileNotFoundError):
        save_ledger_backup(missing, tmp_path / "x.bak")
    assert not missing.exists()

    existing = tmp_path / "taken.bak"
    existing.write_bytes(b"precious")
    with pytest.raises(FileExistsError):
        save_ledger_backup(tmp_path / "ledger.db", existing)
    assert existing.read_bytes() == b"precious"


async def test_ledger_from_backup_keeps_the_blocking_state(live_ledger, tmp_path):
    intent = make_intent(intent_id="blocked-intent")
    await live_ledger.create_intent(intent, status="ROLLED_BACK_FAILED")
    backup = tmp_path / "ledger.bak"
    save_ledger_backup(tmp_path / "ledger.db", backup)

    restored_path = tmp_path / "restored" / "ledger.db"
    counts = create_ledger_from_backup(backup, restored_path)

    restored = PersistenceStore(restored_path, tmp_path / "restored" / "jsonl")
    await restored.initialize()
    try:
        assert counts["intents"] == 1
        assert await restored.count_intents_with_status("ROLLED_BACK_FAILED") == 1
        assert (await restored.get_intent("blocked-intent")) is not None
    finally:
        await restored.close()


@pytest.mark.parametrize("leftover", ["", "-wal", "-shm"])
async def test_creating_a_ledger_never_replaces_existing_files(live_ledger, tmp_path, leftover):
    backup = tmp_path / "ledger.bak"
    save_ledger_backup(tmp_path / "ledger.db", backup)
    target = tmp_path / "target.db"
    occupied = tmp_path / f"target.db{leftover}"
    occupied.write_bytes(b"existing ledger")

    with pytest.raises(FileExistsError):
        create_ledger_from_backup(backup, target)

    assert occupied.read_bytes() == b"existing ledger"
    assert target.exists() == (leftover == "")


async def test_creating_a_ledger_rejects_a_damaged_backup(live_ledger, tmp_path):
    await live_ledger.create_intent(make_intent())
    good = tmp_path / "good.bak"
    save_ledger_backup(tmp_path / "ledger.db", good)

    garbage = tmp_path / "garbage.bak"
    garbage.write_bytes(b"this is not a database" * 100)
    truncated = tmp_path / "truncated.bak"
    truncated.write_bytes(good.read_bytes()[: good.stat().st_size // 2])

    for damaged in (garbage, truncated):
        target = tmp_path / f"{damaged.stem}.db"
        assert get_ledger_integrity(damaged)
        with pytest.raises(ValueError, match="failed verification"):
            create_ledger_from_backup(damaged, target)
        assert not target.exists()
        assert not target.with_name(f"{target.name}.partial").exists()
