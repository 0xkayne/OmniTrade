"""Consistent copies of the execution ledger, and creation of a ledger from such a copy.

A running ledger is a SQLite file in WAL mode, so copying the file alone can miss committed
rows. ``save_ledger_backup`` uses SQLite's online backup, which reads one consistent snapshot
while writers keep running. A ledger is never replaced: ``create_ledger_from_backup`` refuses
any target that already exists, because an older ledger hides orders sent after it was saved.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

SIDECAR_SUFFIXES = ("-wal", "-shm")


def _read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)


def get_ledger_integrity(path: Path) -> list[str]:
    """Return integrity problems found by SQLite; an empty list means the ledger is intact."""
    try:
        with closing(_read_only(path)) as db:
            problems = [row[0] for row in db.execute("PRAGMA integrity_check") if row[0] != "ok"]
            problems += [f"foreign key violation in {row[0]}" for row in db.execute("PRAGMA foreign_key_check")]
    except sqlite3.DatabaseError as exc:
        return [str(exc)]
    return problems


def get_ledger_row_counts(path: Path) -> dict[str, int]:
    with closing(_read_only(path)) as db:
        tables = [
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
        ]
        return {table: db.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] for table in sorted(tables)}


def save_ledger_backup(source: Path, destination: Path) -> dict[str, int]:
    """Write a verified single-file copy of ``source`` and return its row count per table."""
    if not source.is_file():
        raise FileNotFoundError(f"{source}: ledger does not exist; refusing to create an empty one")
    if destination.exists():
        raise FileExistsError(f"{destination} already exists; backups are never overwritten")
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(f"{destination.name}.partial")
    partial.unlink(missing_ok=True)
    try:
        with closing(_read_only(source)) as live, closing(sqlite3.connect(partial)) as copy:
            live.backup(copy)
            copy.execute("PRAGMA journal_mode = DELETE")
            copy.commit()
        problems = get_ledger_integrity(partial)
        if problems:
            raise ValueError(f"backup of {source} failed verification: {problems[:3]}")
        counts = get_ledger_row_counts(partial)
        os.link(partial, destination)
    finally:
        partial.unlink(missing_ok=True)
    return counts


def create_ledger_from_backup(backup: Path, target: Path) -> dict[str, int]:
    """Create a new ledger at ``target`` from a verified backup and return its row counts."""
    if not backup.is_file():
        raise FileNotFoundError(f"{backup}: backup does not exist")
    leftovers = [
        path for path in (target, *(Path(f"{target}{suffix}") for suffix in SIDECAR_SUFFIXES)) if path.exists()
    ]
    if leftovers:
        raise FileExistsError(f"{leftovers[0]} already exists; an existing ledger is never replaced")
    problems = get_ledger_integrity(backup)
    if problems:
        raise ValueError(f"{backup} failed verification: {problems[:3]}")
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f"{target.name}.partial")
    partial.unlink(missing_ok=True)
    try:
        shutil.copyfile(backup, partial)
        os.link(partial, target)
    finally:
        partial.unlink(missing_ok=True)
    return get_ledger_row_counts(target)
