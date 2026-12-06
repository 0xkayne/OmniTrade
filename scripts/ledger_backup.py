#!/usr/bin/env python3
"""Back up the shared execution ledger, verify a backup, or create a ledger from one.

The ledger is the SQLite file named by the runtime profile (--config / OMNITRADE_CONFIG),
the same one every Omnitrade program using these accounts shares. A backup is a consistent
snapshot taken while programs keep running. Creating a ledger never replaces an existing one.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

RESTORE_WARNING = (
    "The new ledger is only as recent as the backup. Orders sent after the backup are not in it.\n"
    "Before submitting anything, compare open orders and positions on every venue with this ledger."
)


def get_profile_ledger(config: Path | None) -> Path:
    from src.cli.runtime import configure_runtime, get_database_path

    configure_runtime(config)
    return get_database_path()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Omnitrade execution ledger backup")
    parser.add_argument("--config", type=Path, default=os.environ.get("OMNITRADE_CONFIG"))
    commands = parser.add_subparsers(dest="command", required=True)
    save = commands.add_parser("save", help="Write a verified snapshot of the profile ledger")
    save.add_argument("destination", type=Path, help="New backup file; an existing file is never overwritten")
    create = commands.add_parser("create", help="Create a ledger from a backup; never replaces one")
    create.add_argument("backup", type=Path)
    create.add_argument("--target", type=Path, help="New ledger path; defaults to the profile ledger")
    check = commands.add_parser("check", help="Verify a ledger or backup with SQLite's integrity checks")
    check.add_argument("path", type=Path)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    from src.persistence.backup import create_ledger_from_backup, get_ledger_integrity, save_ledger_backup

    args = parse_args(argv)
    try:
        if args.command == "save":
            counts = save_ledger_backup(get_profile_ledger(args.config), args.destination)
            print(json.dumps({"backup": str(args.destination), "rows": counts}, indent=2))
        elif args.command == "create":
            target = args.target or get_profile_ledger(args.config)
            counts = create_ledger_from_backup(args.backup, target)
            print(json.dumps({"ledger": str(target), "rows": counts}, indent=2))
            print(RESTORE_WARNING, file=sys.stderr)
        else:
            problems = get_ledger_integrity(args.path)
            print(json.dumps({"path": str(args.path), "problems": problems}, indent=2))
            return 1 if problems else 0
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
