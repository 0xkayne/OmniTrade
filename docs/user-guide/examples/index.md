---
status: current
authority: reference
owner: project maintainers
updated: 2026-10-04
applies_to: Omnitrade CLI, src/cli/agent_api.py and tests/e2e/test_dex_testnet.py
---

# Examples

Runnable examples for every user-facing capability, grouped by feature. All commands assume you
have completed [Quick Start](../getting_started/quickstart.md); credentials and limits live in the
files described under [Configuration](../configuration/index.md).

Add `--dry-run` to preview a flow without sending orders, and `--json` for machine-readable
output. Where a command trades real funds, the examples below use `--network testnet`.

For bounded Arcus / Hyperliquid acceptance checks, use the
[DEX testnet validation guide](dex-testnet-validation.md). Its dedicated pytest entry is read-only
by default; real testnet orders require `--dex-testnet-trades` and retain per-order and run budgets.

## Coordinated execution

### Preview a split order

```bash
uv run omnitrade-quant onefill order --dry-run \
  --base BTC --quote-preference USDT,USDC \
  --product spot --side buy --type market \
  --total-notional-usd 100 \
  --split binance=0.5,hyperliquid=0.5 \
  --network testnet
```

### Execute it with a slippage cap

```bash
uv run omnitrade-quant onefill order \
  --base BTC --quote-preference USDT,USDC \
  --product spot --side buy --type market \
  --total-notional-usd 1000 \
  --split binance=0.5,hyperliquid=0.5 \
  --max-slippage-pct 0.3 \
  --network testnet --yes
```

`--yes` skips the interactive confirmation prompt.

### Mix products across legs

Each leg can override `side`, `product` and `leverage` through the extended `--split` syntax. This
buys spot on Binance and shorts perp on Hyperliquid at 3× in one intent:

```bash
uv run omnitrade-quant onefill order --dry-run \
  --base BTC --quote-preference USDT,USDC \
  --product spot --side buy --type market \
  --total-notional-usd 500 \
  --split "binance=0.5:buy:spot,hyperliquid=0.5:sell:perp:3"
```

### Inspect the result

```bash
uv run omnitrade-quant onefill query 7a3f9b2c-…                          # per-leg fills, fees, transitions
uv run omnitrade-quant onefill list-intents --status ROLLED_BACK_FAILED  # 50 most recent, filtered
```

### Recover a blocked system

A `ROLLED_BACK_FAILED` intent (also called `NEEDS_MANUAL`) blocks every later intent until it is
acknowledged:

```bash
uv run omnitrade-quant onefill recover           # blocked intents + suggested remediation
uv run omnitrade-quant onefill ack <intent-id>   # after manual review, unblocks the system
```

## Venues and instruments

```bash
uv run omnitrade-quant onefill venues                       # configured venues, type, network, symbols
uv run omnitrade-quant onefill instruments --base BTC       # BTC pairs across venues
uv run omnitrade-quant onefill instruments --venue binance  # everything on one venue
uv run omnitrade-quant onefill instruments --market perp    # perp only
uv run omnitrade-quant onefill instruments --refresh        # re-fetch instead of using the 24h cache
```

## Funding rate arbitrage

```bash
uv run omnitrade-arb funding scan --base BTC                        # one-shot spread scan
uv run omnitrade-arb funding run --base BTC --interval 60 --dry-run # daemon, scan only
uv run omnitrade-arb funding positions                              # open hedged positions
uv run omnitrade-arb funding history BTC --venue binance            # historical snapshots
```

Drop `--dry-run` from `omnitrade-arb funding run` to let the daemon open and close hedged positions itself. The
model and its rationale are in
[Funding Arbitrage](../../developer-guide/design/strat-funding-arb.md).

## Price watch and alerts

```bash
uv run omnitrade-watch backfill --network mainnet   # seed candles once, then exit
uv run omnitrade-watch run --network mainnet        # daemon: refresh, evaluate, alert
```

The watchlist lives in `config/watchlist.yaml`; the Telegram `bot_token` and `chat_id` go in
`config/secrets.yaml`. `watch run` also seeds at startup, so running `watch backfill` first is
optional — it only makes that startup seed an incremental top-up.

## Backtesting

```bash
uv run omnitrade-quant backtest run --network mainnet \
  --symbols BTC,ETH,SOL --days 30 --timeframe 5m \
  --capital 10000 --per-trade-usd 2000 --fee-rate 0.0005 \
  --buy-drop 0.10 --sell-rise 0.15 --window-days 5 --cooldown 6
```

`backtest run` replays the same signal engine `watch run` uses, so backtest signals match live
alerts. Without `--symbols` it backtests the whole watchlist, which is slower.

## Trade log

A hand-recorded per-order journal, separate from the orders Omnitrade executes:

```bash
uv run omnitrade-journal record --symbol BTC --side buy --qty 0.01 --price 60000 \
  --tag 龙头 --strategy "10%破位"

uv run omnitrade-journal list --tag 龙头 --json
uv run omnitrade-journal export --format csv --out trades.csv
```

## Calling the same flows from Python

Every capability above has a Python entry point via
[`submit_intent_from_dict`](../api/index.md) for the execution path; the strategy, watch and
backtest flows are driven by `src/cli/bootstrap.py` helpers documented in the
[API Reference](../../developer-guide/reference/api/cli.md).
