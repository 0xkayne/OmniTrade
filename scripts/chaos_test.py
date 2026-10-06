#!/usr/bin/env python3
"""Crash-recovery validation for Omnitrade, using dry-run orders by default.

Real testnet orders require both --execute and --network testnet. Every child
request has a stable UUID; recovery addresses only that request, never other
applications' intents in the shared ledger.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import random
import sqlite3
import subprocess
import sys
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

logger = logging.getLogger(__name__)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Omnitrade crash-recovery test (dry-run by default)")
    parser.add_argument("--iterations", type=int, default=10)
    parser.add_argument("--slow", action="store_true", help="Label an extended run")
    parser.add_argument("--execute", action="store_true", help="Allow real testnet orders in crash trials")
    parser.add_argument("--network", choices=("testnet",), help="Required explicitly with --execute")
    parser.add_argument("--config", type=Path, default=os.environ.get("OMNITRADE_CONFIG"))
    parser.add_argument("--sqlite", type=Path, help="Must match the shared runtime profile")
    parser.add_argument("--jsonl-dir", type=Path, help="Must match the shared runtime profile")
    args = parser.parse_args(argv)
    if args.iterations <= 0:
        parser.error("--iterations must be positive")
    if args.execute and args.network != "testnet":
        parser.error("Real orders require --execute --network testnet")

    from src.cli.runtime import configure_runtime, get_database_path

    runtime = configure_runtime(args.config)
    database = get_database_path()
    if args.sqlite is not None and args.sqlite.resolve() != database:
        parser.error("--sqlite must match the shared runtime profile")
    if args.jsonl_dir is not None and args.jsonl_dir.resolve() != runtime.audit:
        parser.error("--jsonl-dir must match the shared runtime profile")
    args.sqlite, args.jsonl_dir = database, runtime.audit
    return args


def _onefill_cmd(config: Path | None = None) -> list[str]:
    # Execute the actual console script, so killing this PID also stops the worker.
    # Killing an outer `uv run` wrapper could leave its order process running.
    executable = Path(sys.executable).with_name("omnitrade-quant")
    command = [str(executable)]
    if config is not None:
        command.extend(("--config", str(config.resolve())))
    return [*command, "onefill"]


def order_command(intent_id: str, *, execute: bool = False, config: Path | None = None) -> list[str]:
    return [
        *_onefill_cmd(config),
        "order",
        "--intent-id",
        intent_id,
        "--yes" if execute else "--dry-run",
        "--network",
        "testnet",
        "--base",
        "BTC",
        "--quote-preference",
        "USDT",
        "--product",
        "spot",
        "--side",
        "buy",
        "--type",
        "market",
        "--total-notional-usd",
        "20",
        "--split",
        "binance=1.0",
        "--json",
    ]


def _intent_status(sqlite_path: Path, intent_id: str) -> str | None:
    if not sqlite_path.exists():
        return None  # The child can be killed before it creates the request.
    with closing(sqlite3.connect(sqlite_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        exists = connection.execute("SELECT 1 FROM sqlite_master WHERE name='intents' AND type='table'").fetchone()
        if exists is None:
            return None
        row = connection.execute("SELECT status FROM intents WHERE intent_id=?", (intent_id,)).fetchone()
        return row[0] if row else None


def recover_intent(intent_id: str, sqlite_path: Path, config: Path | None = None) -> bool:
    from src.coordinator.state_machine import BLOCKING_STATE, TERMINAL_STATES

    status = _intent_status(sqlite_path, intent_id)
    if status is None:
        logger.info("%s was not persisted before the child stopped", intent_id)
        return True
    if status not in TERMINAL_STATES:
        result = subprocess.run(
            [*_onefill_cmd(config), "recover", "--intent-id", intent_id, "--network", "testnet"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode:
            logger.error("Recovery failed for %s: %s", intent_id, result.stderr or result.stdout)
            return False
        status = _intent_status(sqlite_path, intent_id)
    if status not in TERMINAL_STATES or status == BLOCKING_STATE:
        logger.error("%s remains unresolved: %s", intent_id, status)
        return False
    logger.info("%s settled as %s", intent_id, status)
    return True


def verify_db_consistency(sqlite_path: Path, jsonl_dir: Path) -> list[str]:
    errors = []
    if not sqlite_path.exists():
        return [f"SQLite database was not created: {sqlite_path}"]
    try:
        with closing(sqlite3.connect(sqlite_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                errors.append("SQLite quick_check failed")
    except sqlite3.Error as exc:
        errors.append(f"SQLite error: {exc}")
    path = jsonl_dir / f"audit-{datetime.now(timezone.utc).date().isoformat()}.jsonl"
    if path.exists():
        with path.open() as handle:
            for number, line in enumerate(handle, 1):
                try:
                    json.loads(line)
                except json.JSONDecodeError:
                    errors.append(f"JSONL line {number} is not valid JSON")
    return errors


async def chaos_run(
    iterations: int, sqlite_path: Path, jsonl_dir: Path, *, execute: bool = False, config: Path | None = None
) -> int:
    failures = 0
    for index in range(iterations):
        intent_id = str(uuid.uuid4())
        command = order_command(intent_id, execute=execute, config=config)
        logger.info(
            "Trial %d/%d: %s (%s)", index + 1, iterations, intent_id, "testnet orders" if execute else "dry-run"
        )
        child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        interrupted = False
        try:
            if random.random() < 0.3:
                await asyncio.sleep(random.uniform(0.5, 2.0))
                if child.poll() is None:
                    child.kill()
                    interrupted = True
            stdout, stderr = child.communicate(timeout=60)
            if child.returncode and not interrupted:
                logger.error("Child failed for %s: %s", intent_id, stderr or stdout)
                failures += 1
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate()
            logger.error("Child timed out for %s", intent_id)
            failures += 1
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate()
        try:
            if not recover_intent(intent_id, sqlite_path, config):
                failures += 1
        except subprocess.TimeoutExpired:
            logger.error("Recovery timed out for %s; inspect this intent before continuing", intent_id)
            failures += 1
        for error in verify_db_consistency(sqlite_path, jsonl_dir):
            logger.error(error)
            failures += 1
    logger.info("Chaos validation finished with %d failures", failures)
    return int(bool(failures))


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    return asyncio.run(
        chaos_run(args.iterations, args.sqlite, args.jsonl_dir, execute=args.execute, config=args.config)
    )


if __name__ == "__main__":
    sys.exit(main())
