---
status: current
authority: reference
owner: project maintainers
updated: 2026-12-02
applies_to: omnitrade-quant onefill status/recover/ack, scripts/ledger_backup.py, src/persistence/backup.py
---

# Manual Recovery and Ledger Backup

Use this page when new orders are rejected because the shared execution ledger holds an unresolved
intent, or before you move, restore or back up that ledger. The ledger is the SQLite file named by
the `database` key of your runtime profile. Every program using the same accounts must use the same
ledger, so recovery commands always read it through that profile (`--config` or `OMNITRADE_CONFIG`).

## Recognise a block

A new submission is refused with one of these reasons:

| Reason in the result | Meaning |
|---|---|
| `System is blocked by NEEDS_MANUAL (ROLLED_BACK_FAILED). Manual intervention required.` | An earlier intent ended in `ROLLED_BACK_FAILED`: compensation failed or the exposure could not be established. |
| `Unfinished <STATUS> intent requires recovery before new orders` | An intent in `PENDING`, `VALIDATED`, `EXECUTING`, `PARTIAL_FILLED`, `ROLLING_BACK` or `EXECUTE_TIMEOUT` was interrupted. |

List the intents behind a block:

```bash
uv run --locked omnitrade-quant onefill list-intents --status ROLLED_BACK_FAILED
uv run --locked omnitrade-quant onefill recover
```

## Step 1: read the facts without changing anything

```bash
uv run --locked omnitrade-quant onefill query <intent-id> --json
uv run --locked omnitrade-quant onefill status <intent-id> --refresh --network testnet --json
```

`status --refresh` reads the venue's order and position state on the intent's original network. It never
submits, cancels or compensates, and it never clears a block. Check each leg for `has_unknown_orders` and
`position_check_error`.

## Step 2a: an interrupted, unfinished intent

```bash
uv run --locked omnitrade-quant onefill recover --intent-id <intent-id> --network testnet
```

Use the original network. Recovery never sends the original order again and never opens new exposure.

- An opening intent is returned to the position recorded before it was sent. A filled order is reversed
  even when the venue reports it completely filled, and an order that is still open is cancelled.
- A closing intent never reopens a position. If the close outcome cannot be established it blocks.
- An order whose outcome cannot be found at the venue blocks instead of being treated as zero exposure.

The command exits with `4` when the intent ends as `ROLLED_BACK_FAILED` and `0` when it settles in another state;
any other failure exits non-zero with an error message. Running it again on an intent that already reached a
terminal state returns the saved result and does nothing else.

## Step 2b: an intent in `ROLLED_BACK_FAILED`

This state is not retried automatically. A person must establish what is open on each venue.

1. Review open orders and positions on every venue involved, using the venue's own interface.
2. Correct any residual exposure there. Omnitrade does not do this for you.
3. Acknowledge the intent on its original network:

```bash
uv run --locked omnitrade-quant onefill ack <intent-id> --network testnet
```

`ack` first confirms that the orders are terminal and the positions match the recorded fills. If an order is
unresolved or a position drifts, it refuses, and the intent stays blocking. A successful acknowledgement moves
the intent to `RESOLVED_MANUAL`; other unresolved intents still block.

## What not to do

- Do not edit or delete rows in the ledger to clear a block.
- Do not point a program at a new database to get unblocked. A new ledger carries neither the block nor the
  record of the exposure that caused it.
- Do not use `cancel` for an intent that may have live orders. It only applies to an intent with no persisted legs.

## If another process holds the ledger

Recovery, `ack` and order submission share one execution lock on the ledger file. If another process is
executing or recovering, the command fails with an error that ends with:

```text
Another process is executing or recovering on this database
```

Wait for that process to finish, or stop it. The lock is held by the operating system and is released when the
process exits, including after a crash or `kill -9`. This is verified on a local filesystem. It is not verified
on a network filesystem, so do not share a ledger across hosts.

## Back up the ledger

The script reads the profile from `OMNITRADE_CONFIG`, or from `--config PROFILE` placed before the subcommand.

```bash
uv run --locked python scripts/ledger_backup.py save /path/to/ledger-2026-12-02.bak
uv run --locked python scripts/ledger_backup.py check /path/to/ledger-2026-12-02.bak
```

`save` writes a consistent snapshot of the profile ledger while programs keep running, verifies it with SQLite's
integrity checks, and prints the row count of every table. It refuses to overwrite an existing backup and never
creates a ledger that does not exist. Copying the ledger file by hand is not a backup: committed rows can still be
in the `-wal` sidecar file and would be missing from the copy.

The backup holds the SQLite ledger only, which is the authority for recovery. The JSONL audit trail is a separate
directory named in the runtime profile; copy it separately if you need it.

## Create a ledger from a backup

```bash
uv run --locked python scripts/ledger_backup.py create /path/to/ledger-2026-12-02.bak
uv run --locked python scripts/ledger_backup.py create /path/to/ledger-2026-12-02.bak --target /path/to/new-ledger.db
```

Without `--target`, the new ledger is created at the profile's `database` path. The command refuses when that
path, or its `-wal` or `-shm` file, already exists, so an existing ledger is never replaced. To restore over an
old ledger, move the old files aside yourself first and keep them.

A restored ledger is only as recent as its backup. Orders sent after the backup are not in it, and a block cleared
or raised after the backup is not reflected. Before submitting anything, compare open orders and positions on every
venue with the restored ledger, then use `status --refresh` and `recover` for any intent it lists.
