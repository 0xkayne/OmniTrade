# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Product

**Omnitrade** provides four independent applications: `omnitrade-arb`,
`omnitrade-watch`, `omnitrade-journal`, and `omnitrade-quant`. **oneFill** is a
manual execution feature under `omnitrade-quant onefill`, not the product launcher.

L3 owns business decisions; all real order actions use the common L2 coordinator.
Monitoring and backtesting use L1 market components directly. Cross-venue execution
uses confirmation and compensation, not atomic exchange settlement. Failed openings
restore the recorded baseline; failed closes never reopen exposure. Unknown execution
blocks new trading. See `docs/developer-guide/design/sys-architecture.md`.

Read `docs/docs-paradigm.md` before changing documentation or introducing a new project concept. The current product and domain contract is `docs/developer-guide/design/sys-product-requirements.md`; the current implementation snapshot is `docs/developer-guide/reference/current-status.md`.

Before editing code, read the relevant sections of the directory, coding, and naming
standards under `docs/developer-guide/standards/`. For execution changes, read the key
invariants in `docs/developer-guide/design/sys-architecture.md` and the detailed
contracts in `base-execution-reliability.md` and `base-state-machine.md` in that
directory. These shared design and standards documents are the rule sources.

## Repository status

Omnitrade is the product; the normative package layout is in the directory standards.

The predecessor bot — an autonomous volume-farming / arbitrage-monitoring system that used to
live in `src/legacy/` — was deleted. It had no callers, no tests, and its `volume_farming.yaml`
still targeted a venue that no longer existed, so keeping it only let it rot. The code is in git
history (`git log -- src/legacy`); revive it from there if volume farming is ever wanted again.

The verified current surface (commands, modules, test counts) is
`docs/developer-guide/reference/current-status.md`.

## Disk quota / storage

Use `/softhome/$USER` for source and small persistent files; use `/share/$USER`
for environments, caches, outputs and generated state. Keep one project environment
under `/share/$USER/envs` and `.venv` as its symlink. Check existing targets before
changing links. Existing installations may still have links to `/share_data`; do not
move their databases or environments automatically.

`scripts/verify.sh` resolves scratch paths from the current user and environment.
Runtime profiles resolve database/audit paths relative to the profile; all programs
using the same accounts must share that ledger. Never silently create a new ledger
instead of a historical `onefill.db`. Generated directories and symlinks are ignored
without a trailing slash so both forms stay out of Git.

## Commands

### Setup
```bash
# Install uv first (https://docs.astral.sh/uv/) if not already installed
uv sync --locked --extra dev --group docs
cp config/secrets.testnet.example.yaml config/secrets.testnet.yaml
chmod 600 config/secrets.testnet.yaml
# Keep network: "testnet"; fill in your testnet API keys/private keys
```

### Run the oneFill feature
```bash
# Preview a coordinated order without sending it
uv run --locked omnitrade-quant onefill order --dry-run \
  --base BTC --quote-preference USDT,USDC \
  --product spot --side buy --type market \
  --total-notional-usd 1000 \
  --split binance=0.5,hyperliquid=0.5

# Execute it
uv run --locked omnitrade-quant onefill order \
  --base BTC --quote-preference USDT,USDC \
  --product spot --side buy --type market \
  --total-notional-usd 1000 \
  --split binance=0.5,hyperliquid=0.5 \
  --max-slippage-pct 0.3

# Query / list / cancel / recover
uv run --locked omnitrade-quant onefill query <intent-id>
uv run --locked omnitrade-quant onefill list-intents --status ROLLED_BACK_FAILED
uv run --locked omnitrade-quant onefill recover
uv run --locked omnitrade-quant onefill venues
```

### Tests
```bash
uv run --locked --extra dev --group docs pytest -m "not network"  # default offline gate
uv run --locked --extra dev --group docs pytest tests/exchange -m "not network" -vv
uv run --locked --extra dev --group docs pytest tests/coordinator
uv run --locked --extra dev --group docs pytest tests/e2e/test_dex_testnet.py -s  # live, read-only
```

The dedicated DEX testnet suite defaults to no orders. `--dex-testnet-trades` explicitly enables
bounded live testnet execution: target 25 USD, hard limits 100 USD/order and 5000 USD/run,
midpoint ±0.5% price protection, empty selected positions/orders/spot holdings, and an independent
database under the runtime user's `/share` output directory. Unknown orders and incomplete cleanup
stop later trading. See [DEX testnet validation](docs/user-guide/examples/dex-testnet-validation.md)
for evidence statuses, real WS checks and read-only restart recovery. Do not interpret these low-level
checks as full ordinary Intent support; Hyperliquid unified accounts remain unsupported for
Coordinator perpetual execution. Do not claim live success without the corresponding run report.

### Lint / Format
```bash
uv run --locked --extra dev --group docs ruff check .          # show issues
uv run --locked --extra dev --group docs ruff check --fix .    # safe auto-fixes
uv run --locked --extra dev --group docs ruff format .         # apply formatting
uv run --locked --extra dev --group docs ruff format --check . # verify formatting (the gate that drifts)
```

Local installations can configure a PostToolUse formatting hook. Run
`./scripts/verify.sh lint format` before committing to check the full repository;
the project gate works independently of any local hook configuration.

A commit that is **only** formatting must go into `.git-blame-ignore-revs` (full 40-char SHA), otherwise `git blame` attributes most lines to it. `blame.ignoreRevsFile` is configured locally, and GitHub honours the same file at the repo root.

### Verify (all gates)
```bash
./scripts/verify.sh            # lint · format · arch · skills · diagrams · test · docs
./scripts/verify.sh lint arch  # only the named stages
```
The executable form of the pre-commit checks — it also exports the disk-quota env vars above, which is the part that is easy to get wrong by hand.

### Dependency management
```bash
uv add <package>             # runtime dep
uv add --dev <package>       # dev dep
uv sync --locked --extra dev --group docs  # reinstall from lockfile
uv lock --upgrade            # bump deps
```

## AI development workflow

Skills load at the moments a change passes through. Their text lives in
`docs/developer-guide/harness/`; `.claude/skills/<name>` are relative symlinks to it, which is how
Claude Code discovers them. `docs/developer-guide/harness/index.md` explains the loop and which
parts are enforced by machine versus covered only by judgment. Invoke a skill explicitly
with `/omnitrade-plan` (or its own name). Natural-language selection depends on the
skill description; verify that the relevant skill was read when evaluating invocation.

**Process skills** — the three moments a change passes through:

- `omnitrade-plan` — before designing a change. Reads the `design/` docs whose `applies_to` covers the
  packages being touched, and requires the plan to answer five questions (which layer, which
  dependency edges, which names, which tests, which docs go stale).
- `omnitrade-implement` — before editing `src/` or `tests/`. Reads the three `standards/` docs by
  decision (which section answers which question), plus the four code principles.
- `omnitrade-docs-sync` — after the code is done. Reconciles `docs/` with what changed, separating
  **rules** (survive refactors) from **snapshots** (rot on every change).

**Companion audit skills** — after any feature work, before committing. These exist because a spec
can be correct when written and silently wrong later; nothing else catches that. They report drift
as ledger entries under `harness/drift-ledger/` rather than editing the specs in place.

- `omnitrade-docs-audit`, `omnitrade-naming-audit`, `omnitrade-dirstruct-audit`, `omnitrade-arch-audit` —
  reconciliation-type, one per assertion product.
- `omnitrade-skill-evolve` — self-evolving, reflows "where the skill didn't match reality" from the
  three process skills.

`harness/meta-skills/` is the bootstrap template library the system was built from — frozen, not
project documentation, and excluded from the MkDocs build.

## Architecture

依赖方向自下而上——上层消费下层，下层不知道上层。完整的目录树与允许的依赖边见
`docs/developer-guide/standards/directory-structure.md`。

```text
src/cli/           入口：Typer 命令、bootstrap 装配、agent_api 程序化入口
src/arbitrage/     套利业务：funding/ + spread/，真实执行委托 L2
src/price_watch/   价格监控与 Telegram，通过注入接口使用信号预览和日志
src/trade_log/     人工交易日志服务
src/strategy/      量化：signals/ + algos/ + live.py + backtest/ + onefill/
src/coordinator/   执行内核：Planner → Validator → RiskValidator → Executor → Reconciler
src/market/        市场域对象、行情、Bar、CandleService 与中性时间聚合
src/exchange/      交易所接入：BaseExchange · CCXTExchange · BinanceExchange · ExchangeFactory · OrderbookCache
                   （唯一与 venue 通信的层；可以导入 market，反向禁止）
src/persistence/   SQLite + JSONL；只读写行，不构造领域对象
src/observability/ 指标与结构化日志
```

**改代码前先读对应的权威文档**，本文不重复它们的内容：

| 主题 | 文档 |
|---|---|
| 系统架构、核心工作流、落盘映射 | `docs/developer-guide/design/sys-architecture.md` |
| 产品边界、Intent/Leg、逐腿覆盖、终态 | `docs/developer-guide/design/sys-product-requirements.md` |
| 状态机（Intent / Leg 状态与合法转移） | `docs/developer-guide/design/base-state-machine.md` |
| 协调流程五个阶段 | `docs/developer-guide/design/base-coordination-pipeline.md` |
| 市场层 / 交易所层 / 持久化层 | `docs/developer-guide/design/base-{market,exchange,persistence}-*.md` |
| 策略框架与四个功能域 | `docs/developer-guide/design/strat-*.md` |
| 目录层级、依赖方向、命名 | `docs/developer-guide/standards/` |

### Configuration

- `--config` / `OMNITRADE_CONFIG` selects the shared runtime profile; paths resolve beside that file.
- `config/quant.example.yaml` defines the first spot task; real trading requires explicit CLI `--execute`.

- `config/exchanges.yaml` — 每个 venue 的启用开关、网络、费率、symbol；Binance `market_families` 默认 `[spot, usdm]`，`coinm` 显式开启，产品 URL 由适配器派生。
- `config/risk.yaml` — 盘前限额：单笔最大名义、当日亏损上限、单所敞口、速率限制。
- `config/watchlist.yaml` — `omnitrade-watch` 监控的标的与分类标签。
- `config/secrets.testnet.yaml` / `config/secrets.mainnet.yaml` — 交易所凭据，gitignored，必须有匹配的
  `network` 标记。**schema 按 venue 不同**（Binance 用 `apiKey` + `secret`；Hyperliquid 用
  `master_wallet_address` + `api_wallet_address` + `api_wallet_private_key`；Arcus 用网页对应的 Ed25519 `api_key` + `api_signing_key` 和主钱包 `master_wallet_address`）。
- Arcus / Hyperliquid 共同模型是主账户授权独立 API 签名密钥。Arcus `api_key` 是 Ed25519
  原始公钥；Hyperliquid `api_wallet_address` 是 secp256k1 派生的 EVM 地址；字段与密钥不可互换。
  Arcus 旧 `address` / `wallet_address` secrets 字段应迁移为 `master_wallet_address`；协议
  `address` / `ad` 保持不变。
- 凭据字符串统一双引号，空值用 `""`，不用裸值或 `null`，避免 YAML 数值转换丢格式。
  这是填写规范，不拒绝已解析为字符串的单引号；业务 bool/number 保持原类型。
- `config/secrets.yaml` — Telegram 等公共凭据，gitignored。三个文件分别有对应 example 模板。
- `src/cli/config.py` 按显式网络覆盖 → venue `default_network` → `testnet` 统一选择地址和凭据，
  支持混合默认网络，不跨网络或旧文件回退。smoke/canary 固定测试网；适配器不自行读文件。

## Critical invariants (don't break these)

These are load-bearing properties that future Claude sessions should preserve unless explicitly told otherwise:

1. **Every `create_order` is preceded by a persisted leg row.** Executor must write to SQLite/JSONL before issuing the call. Crash-after-send must be recoverable.
2. **`NEEDS_MANUAL` blocks all subsequent Intents.** Don't add "retry" or "auto-recover from NEEDS_MANUAL" paths — escalation to a human is the design.
3. **Per-leg `product`/`side`/`leverage`/`contract_type`/`settlement_asset` override Intent defaults.** `Intent.product`, `Intent.side`, and `Intent.leverage` are defaults — any leg can override them via `LegConfig` (parsed from the `--split` extended syntax). A single Intent can mix spot/perp, buy/sell, and different leverage levels across venues. Spot legs must have leverage=1 (enforced in `Intent.__post_init__`).
4. **The Market layer (`Asset`/`Instrument`/`Quote`) is the only place that knows venue-native symbols.** Higher layers use Instrument objects; CLI uses `--base` and `--quote-preference`. Never let `BTCUSDT` leak into Coordinator code.
5. **Coordinator phases are pure-ish:** Planner and Validator have no side effects. Executor and Reconciler do. Tests rely on this — keep it.

6. **Never mix native quantity with base exposure.** Spot native quantity is base units; perp native quantity is contract count. Use Instrument conversion helpers for contract size and inverse pricing. Persist native fills as well as displayed base exposure.
7. **Open/close are explicit.** Perp open must not reduce an opposite position; close uses reduce-only and never reopens on failure. Rollback restores the pre-send baseline. `status --refresh` only reads facts; `ack` verifies terminal orders and matching positions before clearing a block.
8. **Shared ownership and progress.** Stable owner/task identities, persistent rate counters and database execution locks coordinate trading programs. Normal confirmed spot dust stays separately owned; unknown or compensation residuals still block.
9. **Binance family and network routes are fixed.** One venue owns spot/usdm/coinm clients, credentials never cross networks, and switching requires rebuilding clients. COIN-M is opt-in and excluded from both arbitrage paths. See `docs/developer-guide/design/base-binance-integration.md`.

## Pre-removal / pre-cleanup checklist

When deleting a feature, dependency, or config:

1. `grep -ri 'X' . --include="*.py" --include="*.yaml" --include="*.md" --include="*.toml"` for ALL references — code, configs, docs, lockfiles, `pyproject.toml` extras
2. Check both `pyproject.toml` and `uv.lock` for stale deps
3. Check `.gitignore` for any rules that referenced the removed path
4. After delete, run `./scripts/verify.sh lint test` to surface broken imports / tests
5. Keep `.gitignore` changes in their own commit, not bundled with feature commits

(This checklist exists because past removal sessions left orphan references that needed second-round fixes.)

## Key dependencies

- `ccxt` — async exchange connectivity. [Binance docs](https://docs.ccxt.com/#/exchanges/binance) · [Hyperliquid docs](https://docs.ccxt.com/#/exchanges/hyperliquid)
- `aiohttp` — async HTTP sessions

### Exchange-specific ccxt notes

**Binance:**
- Factory constructs `BinanceExchange`, with private `binance`, `binanceusdm`, and `binancecoinm` clients. Spot loads only spot; futures clients expose only perpetuals. Do not route through generic `CCXTExchange` or access raw clients.
- Demo trading: enable before market loading and verify the family REST/WS endpoints. No fallback to Spot Testnet, old Futures Testnet, or mainnet is permitted.
- Private methods route using Instrument family and settlement metadata. Native account caches separate spot/usdm/coinm; UM/CM share the REST request budget.
- Auth uses this project's HMAC `apiKey` + `secret` contract; each family must independently pass private account/mode checks. Public success is not order permission evidence.

**Hyperliquid:**
- Network: `CCXTExchange._build_ccxt_config` pins both `options.testnet` and `options.sandboxMode` after option merging so endpoints and signature domain match. API Wallet approval must exist on that network.
- Auth YAML: `master_wallet_address` is the funded query account; `api_wallet_address` and `api_wallet_private_key` identify a separate approved API Wallet. Both API fields are required together, the derived address must match, and the API address must differ from master. Empty API fields allow read-only use. Reject old `walletAddress` / `wallet_address` / `privateKey` / `private_key` aliases; do not accept the master signer.
- Internal CCXT mapping remains `master_wallet_address` → `walletAddress`, `api_wallet_private_key` → `privateKey`; these CCXT names are not public YAML fields. Optional `vaultAddress` targets signed actions via CCXT options; it alone does not redirect public account reads.
- Public balance reads do not verify signer approval. Arcus account/fill reads are also public; use `master_wallet_address` / `api_key` / `api_signing_key` for Arcus, rejecting old `address` / `wallet_address` / `apiKey` / `private_key` / `privateKey` aliases.
- ccxt defaults to `swap` (perpetual) market type — correct for Hyperliquid.
- `pytest` / `pytest-asyncio` — `asyncio_mode = auto` set in `pyproject.toml`
- `ruff` — lint + format, configured in `pyproject.toml`

For current dependencies and validation commands, see `docs/developer-guide/reference/current-status.md`.
