---
status: current
authority: normative
owner: project maintainers
updated: 2026-12-02
applies_to: scripts/verify.sh, tests/, tests/e2e/test_dex_testnet.py, omnitrade-arb, omnitrade-watch, omnitrade-journal, omnitrade-quant
---

# 验收标准

本文定义一个应用或能力在什么条件下可以被称为"成熟"，以及每个条件必须由哪一类证据满足。
它只写**规则**；某一天哪些条件已经满足属于快照，见[当前实现状态](../reference/current-status.md)
和每次运行自己的报告。

## 1. 证据等级

条件按证据强度分为五级。**高等级条件不能由低等级证据代替**：源码存在、离线测试通过都不证明
真实撮合、签名权限、网络延迟或部署环境中的锁行为。

| 等级 | 证据 | 来源 | 能证明 | 不能证明 |
|---|---|---|---|---|
| L0 | 离线门禁 | `./scripts/verify.sh`，CI 在 Python 3.10 与 3.12 上各运行一次 | 逻辑、状态机、依赖方向、文档与图一致 | 任何真实交易所行为 |
| L1 | 本机进程级 | 子进程、硬杀进程、多进程竞争、备份往返等离线测试，随 `pytest -m "not network"` 运行 | 进程崩溃后的磁盘状态、锁释放、账本备份 | 网络文件系统、真实交易所 |
| L2 | 测试网只读 | `tests/e2e/test_dex_testnet.py` 不带 `--dex-testnet-trades`；`omnitrade-quant onefill binance-smoke` | 连通性、行情、账户模式、基线可读 | 签名、下单、订单生命周期 |
| L3 | 测试网受限交易 | 显式 `--dex-testnet-trades` 或 `--allow-orders` 的运行报告；`omnitrade-arb spread testnet-canary` | 受限额度内的订单生命周期、补偿、恢复 | 主网、其他账户模式、其他产品 |
| L4 | 主网 | 本文不定义 | — | — |

L2 和 L3 的结果只以该次运行的报告为准，状态含义见
[DEX 测试网验证](../../user-guide/examples/dex-testnet-validation.md)：`PASS` 只证明该检查本身；
`BLOCKED` 与 `UNSUPPORTED` 必须保留在报告里，不得解释为通过。**不得在没有对应运行报告时声称真实成功。**

主网没有验收等级。任何主网运行都需要显式选择网络，并作为单独的决定，不能由低于 L3 的证据推出。

## 2. 全部应用共同条件

| 编号 | 条件 | 等级 | 检查方式 |
|---|---|---|---|
| C1 | 门禁全部阶段通过：lint、format、arch、skills、diagrams、test、docs | L0 | `./scripts/verify.sh`；合并前 CI 通过 |
| C2 | 层级依赖方向没有未登记的边 | L0 | `tests/test_architecture.py` |
| C3 | 默认是预演或只读；真实下单需要显式开关 | L0 | CLI 测试断言默认行为；见各应用条件 |
| C4 | 同一账户集合共用同一个执行账本 | L0 | 运行配置要求显式 `database`；见[配置](../../user-guide/configuration/index.md) |

## 3. 执行内核条件（套利、量化实盘、oneFill）

这些条件约束 L2 协调器。任何经由它真实下单的应用都以它们为前提。

| 编号 | 条件 | 等级 | 检查方式 |
|---|---|---|---|
| E1 | 每次发单之前，订单与腿的记录已落盘 | L0 | `tests/coordinator/test_leg_orders.py` 中发送标记之前崩溃的用例 |
| E2 | 重复提交同一 Intent 返回已记录结果，不重复下单 | L0 | `tests/coordinator/test_executor_reliability.py` |
| E3 | 无法确认的订单不被当作零敞口，阻断后续 Intent | L0 | `tests/coordinator/test_executor_reliability.py` 中的未知订单用例 |
| E4 | 进程在发单各检查点被硬杀后，恢复不重发原单、不复用客户端订单 ID，结果为已压平或阻断 | L1 | 进程级崩溃恢复用例 |
| E5 | 执行锁、任务锁在进程间互斥，持有者被杀后释放 | L1 | `tests/persistence/` 中的跨进程锁用例 |
| E6 | 账本备份是一致快照，由备份创建账本不替换现有账本，阻断状态保留 | L1 | `tests/persistence/` 中的备份用例 |
| E7 | 每个启用的 venue 在测试网只读运行中连接通过，基线检查没有 `BLOCKED` | L2 | 只读运行报告 |
| E8 | 受限交易运行报告没有 `FAIL` 或 `BLOCKED`，没有未知订单，结束时选定市场无残余敞口 | L3 | `--dex-testnet-trades` 运行报告；Binance 用 `binance-smoke --allow-orders` |
| E9 | 重启后读取订单与周期记录，不重复提交 | L3 | 同一运行报告中的重启回读检查 |

E7 以后的条件只能由真实运行满足。缺少测试网凭据，或网络不可达（例如某些地区对 Binance 现货
返回 HTTP 451），对应条件就是**未验证**，不是通过。

## 4. 各应用的附加条件

### `omnitrade-arb`

| 编号 | 条件 | 等级 | 检查方式 |
|---|---|---|---|
| A1 | 资金费率与价差只发出交易意图，真实下单经 L2 | L0 | `tests/test_architecture.py` 与 `tests/arbitrage/` |
| A2 | 价差真实执行只在显式测试网模式 | L0 | `omnitrade-arb spread` 命令的测试 |
| A3 | 测试网周期完成开仓与平仓并恢复基线 | L3 | `omnitrade-arb spread testnet-canary` 的运行报告 |
| A4 | 中断的周期出现在只读恢复列表并阻断其他请求 | L0 | `omnitrade-arb spread recover` 与持久化测试 |

### `omnitrade-watch`

| 编号 | 条件 | 等级 | 检查方式 |
|---|---|---|---|
| W1 | 没有交易权限：不依赖 `coordinator` | L0 | `tests/test_architecture.py` |
| W2 | 通知发送失败不泄漏令牌，不终止监控 | L0 | `tests/price_watch/test_telegram.py` |
| W3 | K 线缓存带完整市场身份，历史无身份缓存只经显式映射导入 | L0 | `tests/market/` 与 `omnitrade-watch migrate-candles` 的测试 |

### `omnitrade-journal`

| 编号 | 条件 | 等级 | 检查方式 |
|---|---|---|---|
| J1 | 只有人工记录进入台账，不自动复制执行审计 | L0 | `tests/trade_log/` |
| J2 | 记录、查询、导出往返一致 | L0 | `tests/cli/` 中 journal 命令的测试 |

### `omnitrade-quant`

| 编号 | 条件 | 等级 | 检查方式 |
|---|---|---|---|
| Q1 | 回测按全局时间推进，下一根开盘成交，并把成交反馈给组合 | L0 | `tests/strategy/` |
| Q2 | 实盘默认预演，真实运行需要显式 `--execute` | L0 | `tests/cli/test_applications.py` |
| Q3 | 实盘只接受现货标的，卖出只使用该任务实际持有的数量 | L0 | `tests/strategy/test_live.py` |
| Q4 | 同一任务不会被两个进程同时运行 | L1 | `tests/persistence/` 中的任务锁用例 |
| Q5 | oneFill 的 `recover` 不重试终态，`ack` 在订单或仓位未确认时拒绝，见 [CLI Reference](../../user-guide/cli/index.md) | L0 | `tests/coordinator/test_executor_reliability.py`、`tests/coordinator/test_inverse_execution.py` 与 `tests/cli/test_commands.py` |

## 5. 声明"成熟"的规则

1. 声明某个应用成熟，必须列出它适用的全部条件（第 2、3、4 节）及各自的证据，不得省略未满足的条件。
2. 一个条件的证据必须达到表中等级。L2、L3 条件引用具体运行报告，报告须含运行 ID 和输出目录。
3. 条件未验证时写"未验证"，并说明原因：缺少凭据、网络不可达、尚未运行。
4. 新增条件时在本文登记，并说明检查方式。无法检查的条件不写入本文。
5. 修改条件对应的行为时，同一次变更更新本文和检查它的测试。
