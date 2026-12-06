# scripts/

仓库的开发辅助脚本，不属于四个产品 CLI 入口。脚本在本地开发时显式运行。

| 脚本 | 用途 | 运行方式 |
|---|---|---|
| `verify.sh` | 提交前的验证门禁：`lint` · `format` · `arch` · `skills` · `diagrams` · `test` · `docs` 七个阶段；补齐下述存储约定所需的环境变量 | `./scripts/verify.sh` 或 `./scripts/verify.sh lint arch` |
| `render_diagrams.sh` | 把 `docs/assets/*.dot` 渲染为同名 `.svg`。`--check` 模式比对两者是否一致（已接进 `verify.sh` 的 `diagrams` 阶段），**禁止手工编辑 `.svg`**——它是生成物。渲染通过 `diagram-fonts.conf` 固定为 Liberation Sans，需要 `graphviz` 与 `fonts-liberation`，缺少字体时脚本报错而不是静默换字体 | `./scripts/render_diagrams.sh` 或 `./scripts/render_diagrams.sh --check base-market-layer` |
| `validate_skills.py` | 默认校验项目技能的 frontmatter、名称唯一性以及 `.agents/skills/`、`.claude/skills/` 两套相对链接；显式传入目录时仅校验该技能定义 | `uv run --locked python scripts/validate_skills.py` |
| `chaos_test.py` | 默认以 dry-run 请求验证中断；为每个请求生成 UUID，终止实际订单子进程后调用 `omnitrade-quant onefill recover --intent-id ID --network testnet` 核对该请求，并检查 SQLite 与 JSONL 可读性 | `uv run --locked python scripts/chaos_test.py --iterations 10` |
| `ledger_backup.py` | 备份共享执行账本、校验备份、由备份创建账本。`save` 用 SQLite 在线备份生成已校验的单文件快照；`create` 拒绝替换已存在的账本。账本路径取自运行配置，流程见[人工恢复与账本备份](../docs/user-guide/configuration/manual-recovery.md) | `uv run --locked python scripts/ledger_backup.py save BACKUP` |
| `benchmark.py` | 测试网执行管线基准，默认 dry-run，采集各阶段耗时与实际结果 | `uv run --locked python scripts/benchmark.py run --mode dry-run --trials 20` |
| `analyze_benchmark.py` | 离线读取原始记录，按实际日期、网络、样本数量和状态生成耗时图表 | `uv run --locked python scripts/analyze_benchmark.py <run-dir>` |

## 存储约定

源码与小型持久化文件放在 `/softhome/$USER`；环境、缓存、日志及生成物放在 `/share/$USER`。
每个项目独享一个 `/share/$USER/envs/` 下的 uv 环境，仓库中的 `.venv` 使用符号链接；
变更前先检查已有链接目标。历史安装可能仍使用 `/share_data`，不得自动搬迁环境或数据库。

`verify.sh` 从当前用户和环境变量解析缓存、临时目录及文档输出位置，支持调用方覆盖；
运行 Python 命令使用 `uv run --locked`，同步环境使用 `uv sync --locked --extra dev --group docs`。
共享交易账户的程序必须通过同一个 runtime profile 使用同一执行账本；profile 内的路径
相对配置文件解析，不能因改程序名而新建空账本、丢失旧库存或阻断状态。

## 输出位置

Benchmark 原始数据默认写到 `$OMNITRADE_BENCHMARK_DIR/<日期>/raw`；未设置该环境变量时用
`/share/<当前用户>/outputs/omnitrade-benchmark/<日期>/raw`，运行时读取当前账户。单次运行可用
`--output-dir` 覆盖。原始记录与图表属于可重建生成物，存储在个人 `/share` 目录。

Benchmark 与 chaos 使用 `--config` 或 `OMNITRADE_CONFIG` 指定共享测试网账本和审计目录。
Benchmark 的真实订单须显式 `--mode live --venue binance --product spot`；chaos 的真实订单须显式
`--execute --network testnet`。两者均不支持主网；默认 dry-run 仍会读取测试网行情并保存预演记录。
Chaos 会报告恢复失败和未解决状态，不能仅通过列出人工阻断记录宣称恢复成功。

图表使用已记录的阶段墙钟时间，不把并发腿耗时直接相加为总延迟。规划器分摊到各腿的行情耗时
不是独立测得的交易所 API 延迟；分析程序不据此输出未经验证的瓶颈原因。
