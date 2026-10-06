# Omnitrade

Omnitrade provides funding and price-spread arbitrage, price monitoring with Telegram,
a manual trade journal, and quantitative strategy execution and backtesting. **oneFill**
is the manual coordinated execution feature inside the quantitative application.

| Application | Commands | Business module |
|---|---|---|
| `omnitrade-arb` | `funding`, `spread` | `src/arbitrage/` |
| `omnitrade-watch` | `run`, `backfill`, `migrate-candles` | `src/price_watch/` |
| `omnitrade-journal` | `record`, `list`, `export` | `src/trade_log/` |
| `omnitrade-quant` | `run`, `backtest`, `onefill` | `src/strategy/` |

All real orders use the shared L2 coordinator. Monitoring and backtesting use the
market components directly. The old `onefill` executable is no longer installed.

![Omnitrade architecture](docs/assets/sys-architecture.svg)

## Use with Codex or Claude Code

You can use either **Codex** or **Claude Code** to work with Omnitrade. The repository
comes preconfigured for both coding agents with a complete development harness
closely integrated with its documentation system.

After installing and signing in to your preferred tool, start it from the repository
root:

| Tool | Start | Project instructions | Project skills | Explicit skill invocation |
|---|---|---|---|---|
| Codex | `codex` | [AGENTS.md](AGENTS.md) | `.agents/skills/` | `$omnitrade-plan`; `/skills` lists available skills |
| Claude Code | `claude` | [CLAUDE.md](CLAUDE.md) | `.claude/skills/` | `/omnitrade-plan` |

Each tool has its own project instructions. Both discover the same skill sources
in the documentation through relative links. The harness covers planning,
implementation, documentation synchronization, documentation/naming/directory/
architecture audits, workflow improvement, and executable verification gates.
Skills guide the agent to the relevant design and standards documents as work proceeds.

See the [Harness guide](docs/developer-guide/harness/index.md) for the workflow and
maintenance rules. Natural-language requests can select relevant skills; use explicit
invocation when you want a particular workflow. Verify project skill definitions and
both discovery entry points with `./scripts/verify.sh skills`.

## Getting started

Python 3.10+ and [uv](https://docs.astral.sh/uv/) are required.

```bash
git clone https://github.com/0xkayne/OmniTrade.git
cd OmniTrade
uv sync --locked --extra dev --group docs
cp config/secrets.testnet.example.yaml config/secrets.testnet.yaml
chmod 600 config/secrets.testnet.yaml
```

Fill in credentials for your enabled venues, retaining `network: "testnet"`.
Mainnet credentials use the separate `config/secrets.mainnet.yaml` file;
Telegram credentials use `config/secrets.yaml`. See the
[credential guide](docs/user-guide/configuration/credentials.md).

Every application using the same accounts must use the **same runtime profile and
execution database**. Profile paths resolve relative to the profile file:

```bash
cp config/runtime.example.yaml config/runtime.yaml
# Review database, exchanges, risk, audit and watchlist paths before use.
export OMNITRADE_CONFIG="$PWD/config/runtime.yaml"
```

The example points to the existing `data/onefill.db` ledger. Preserve that path when
upgrading an existing installation. A new installation may explicitly select
`data/omnitrade.db`. Starting against an empty database would lose the old inventory,
pending executions and blocking state; Omnitrade requires an explicit profile when
it detects the old default ledger.

Preview a oneFill order:

```bash
uv run --locked omnitrade-quant onefill order --dry-run \
  --base BTC --product spot --side buy --type market \
  --total-notional-usd 100 --split binance=1 --network testnet
```

Preview the configured spot strategy:

```bash
uv run --locked omnitrade-quant run \
  --strategy-config config/quant.example.yaml --once
```

`run` defaults to testnet preview. Real strategy execution requires `--execute`;
mainnet also requires `--network mainnet`. The first live strategy is `pair_band`,
spot long-only, with fixed USD buys and closes limited to its own inventory.

Other applications:

```bash
uv run --locked omnitrade-arb funding scan --base BTC
uv run --locked omnitrade-watch run --dry-run
uv run --locked omnitrade-journal list --json
uv run --locked omnitrade-quant backtest run --days 30 --symbols BTC,ETH --json
```

[CLI reference](docs/user-guide/cli/index.md) describes options, recovery and exit
codes. Run each executable with `--help` for its current command surface.

## Execution and data contracts

The coordinator persists before sending, uses stable order IDs and protected
prices, and confirms actual fills. Incomplete openings compensate toward their
pre-send baseline. Failed closes retain the reduction and never reopen exposure.
Unresolved or unknown execution blocks new trading until verified recovery.
Cross-venue compensation cannot guarantee atomic exchange settlement.

Inventory ownership, rate counters, task progress and global blocking are shared
through SQLite. Spot fees affect owned inventory; only verified, untradeable
residuals from a normal spot exit become nonblocking `RESIDUAL_DUST`. Dust remains
owned and recorded separately. Existing external assets are not claimed by a strategy.

Historical candles now include network, venue, product and symbol identity. Old
candle rows remain intact and require an explicit mapping to import:

```bash
# Edit the example to describe the true origin of your historical data.
uv run --locked omnitrade-watch migrate-candles \
  --mapping config/candle-mapping.example.yaml
```

Automatic arbitrage supports linear perpetuals. Price-spread execution remains
restricted to guarded testnet cycles. Existing inverse perpetual support remains
available through oneFill. Binance execution requires ordinary accounts, one-way
positions and single-asset margin; adapter support alone does not establish support
for other account modes.

## Development

```bash
scripts/verify.sh
```

This runs lint, formatting, architecture, skill and diagram checks, offline tests,
and the strict documentation build. Generated state belongs under `/share/$USER`;
use a project-specific environment there and keep `.venv` as a symlink.

Offline tests do not prove live exchange behavior. Dedicated testnet validation is
separately gated; see [DEX testnet validation](docs/user-guide/examples/dex-testnet-validation.md).

- [System architecture](docs/developer-guide/design/sys-architecture.md)
- [Developer guide](docs/developer-guide/index.md)
- [Current implementation](docs/developer-guide/reference/current-status.md)
- [Documentation site source](docs/index.md)
