---
status: current
authority: normative
owner: project maintainers
updated: 2026-10-04
applies_to: src/arbitrage/spread/, src/coordinator/, omnitrade-arb spread
---

# 跨交易所价差套利

价差套利在 L3 决定交易对、方向、目标数量和退出时机，真实订单统一交给 L2 执行内核。
它与资金费率套利共同属于 `omnitrade-arb`，通过 `spread` 子命令组织。

当前保留离线模拟、只读测试网检查和单周期测试网 Canary。真实执行仅支持 Arcus、Hyperliquid、
Binance 中不同交易所的线性单位永续，主网在业务执行边界明确拒绝。
反向合约、现货与永续混合对冲及不同基础资产组合不进入这条自动执行路径。

## 机会与模块边界

机会计算使用目标数量对应的盘口深度 VWAP，扣除费用、滑点、资金费和延迟预留。
报价过期、深度不足或机会级风控不通过时不提交执行请求。业务计算位于
`src/arbitrage/spread/` 的扫描、盈利模型和风险模块。

扫描配置的数量单位是基础资产。读取线性合约盘口前转换为各交易所的原生数量，费用和
名义金额按 Instrument 的数量单位与合约乘数计算；机会风控取两腿较大的名义金额。
这使不同乘数的线性合约可正确比较，但不扩大当前真实执行的单位合约范围。
报价必须属于指定网络及合约，不能以同交易所的其他合约报价替代。

```mermaid
flowchart TB
    CLI[omnitrade-arb spread] --> APP[L3 扫描 / 周期 / Canary]
    APP --> MARKET[L1 行情与市场对象]
    APP -->|Intent.from_legs| L2[L2 Orchestrator]
    L2 -->|执行结果与所有权数量| APP
    L2 --> ADAPTER[L0 交易所适配器]
    L2 --> AUDIT[公共订单 / 成交 / 持仓账本]
    APP --> CYCLE[套利周期与执行引用]
```

`HedgedExecutor` 现在负责周期到公共交易请求的转换及结果映射。它要求注入共享的
`Orchestrator`；不会直接发送、撤销或确认交易所订单。其名称保留业务接口含义，
订单生命周期由 L2 的 `Executor`、`LegOrderManager` 和 `Reconciler` 负责。

过去在 L3 内补齐成交不足一腿的机制已移除。继续维护两套发送、确认和恢复逻辑会使风控、
所有权和阻断互相隔离，因此采用同一可靠执行路径。读行情与账户基线仍由注入的只读接口提供。

## 请求、结果与周期

每个周期使用稳定的 `task_id=cycle_id` 和 `owner="arbitrage.spread"`。
开仓、关闭分别关联确定的 `cycle_id:open`、`cycle_id:close` Intent，L2 再生成稳定订单身份。
每条腿明确 Instrument、数量、方向、开平仓语义和独立的限价。

| 场景 | L2 行为 | 周期行为 |
|---|---|---|
| 两腿完整开仓 | 返回 `ALL_FILLED`，保存所有权与实际数量 | 进入 `OPEN` |
| 开仓不完整，补偿成功 | 返回 `ROLLED_BACK`，恢复执行前基线 | 周期以 `CLOSED` 结束，报告仍保留 `ROLLED_BACK` |
| 开仓预检拒绝或预演 | 无真实开仓 | 不登记 `OPEN` |
| 未知订单或补偿未完成 | 保留执行身份和公共阻断 | 进入 `RECOVERY` |
| 两腿完整关闭 | 返回 `ALL_FILLED`，所有权数量归零 | 进入 `CLOSED`；Canary 另做账户核对 |
| 部分关闭或关闭结果未知 | 保留已减少的持仓，禁止反向开仓补回 | 进入 `RECOVERY` |

关闭请求读取 L2 所有权账本中的实际原生数量，不重新按初始美元金额或旧周期目标估算。
相同周期的重复开仓调用要求先恢复，不能再次发送原单。历史的 `PARTIAL_OPEN`、`HEDGING`、
`UNHEDGED` 等周期状态保留用于读取旧数据，新执行不再通过补齐一腿来接受部分开仓。

结果映射同时核对所有权数量：开仓必须得到方向正确且数量匹配的两腿，关闭或补偿结束必须
确认库存归零。库存仍有未知状态、未完成请求、dust 或与结果不一致时保留 `RECOVERY`。
取消或异常发生在 L2 提交之后、业务结果写入或最终账户检查期间，同样持久化恢复阻断。

## 持久化和恢复

新周期只在 `arbitrage_cycles` 保存业务信息及 `execution_context_json`：标记
`managed_by="coordinator"`，并关联任务、完整交易对上下文与开平仓 Intent。
若进程在周期写入后、对应 Intent 写入前退出，该周期仍进入公共阻断和只读恢复列表；
正常初次提交仅以完全匹配的业务身份与请求身份豁免本周期，不豁免其他遗留周期。
订单身份、确认、逐笔成交、费用和补偿记录统一写入公共 L2 表；不会重复写入旧
`arbitrage_cycle_legs` 或 `arbitrage_fills`。

`ArbitrageRecovery` 分两种读取路径：

- 新周期通过 L2 查询执行结果、刷新订单及账户事实，再读取所有权数量。未知订单或账户漂移仍为
  `RECOVERY`，不能仅凭缓存库存把周期改为 `OPEN` 或 `CLOSED`。
- 旧周期保留既有订单身份，使用 L2 的只读旧订单检查接口。缺失网络、交易对或可靠订单事实时
  进入 `MANUAL_REVIEW`，不自动认领、重发或清除记录。

旧成交的重复 ID 必须对应同一腿和相同数量、价格；发生跨合约 ID 冲突或成交事实改变时保留原记录，
进入人工核对。旧 `arbitrage_fills` 表的费用零默认值属于历史结构，不能用于断言费用已确认；
新执行的费用完整性由公共 L2 账本表示。

周期恢复不发送新订单。需要补偿或处理执行阻断时使用公共执行恢复入口。旧未完成周期、
`MANUAL_REVIEW` 及新周期的未解决恢复状态参与公共阻断；单独启动其他 L3 程序不能绕过它。

`omnitrade-arb spread recover --json` 只读列出实际参与公共阻断的周期，包含保存的原因、
执行上下文和旧订单身份。它不会连接交易所、重发订单、确认结案或清除阻断；
历史 `MANUAL_REVIEW` 仍等待人工核对。该入口与 L2 使用同一阻断查询，避免旧记录被管理界面遗漏。

## 测试网 Canary

`TestnetCanary` 通过 `omnitrade-arb spread testnet-canary` 验证一个开仓再关闭的周期：

1. 检查精确确认串、两个不同交易所、测试网凭据和当前线性单位永续 Instrument。
2. 确认双方账户初始仓位为零且没有挂单，账本没有待处理周期；检查 IOC、client order ID、
   数量精度、每腿预算和每笔 100 USD 硬上限。
3. 开仓、关闭前分别读取盘口。价格必须在中价 ±0.5% 内，使用 ±0.4% 的初始限价及交易所有效
   tick；深度不足、最小数量不满足或超预算时拒绝该阶段。
4. 通过共享 L2 执行。只有完整开仓才进入关闭步骤；关闭后再次确认实际账户归零、无挂单，
   再把周期记为 `CLOSED`。
5. 关闭行情保护失败、账户核对失败、异常或取消时保留 `RECOVERY` 和原执行关联。

Canary 先保存恢复阻断，再读取关联执行结果用于报告。执行引用不存在或查询失败不能清除阻断。

```bash
uv run --locked omnitrade-arb spread testnet-canary \
  --venue-a arcus --venue-b hyperliquid --base BTC --quantity 0.0001 \
  --max-notional-usd 25 --confirm TESTNET_CANARY --json
```

Canary 固定使用测试网配置。交易所凭据保存在 `config/secrets.testnet.yaml`，必须带有正确的
网络标记；缺少任一方私有凭据时拒绝。`testnet-smoke` 只做连通性读取，不发送交易请求。
[DEX 测试网验证](../../user-guide/examples/dex-testnet-validation.md)提供独立的显式交易验证流程。

## 验证

`tests/arbitrage/spread/` 覆盖行情和盈利计算、L2 委托、周期结果映射、测试网与预算门控、
未知订单不重发、取消后的身份保留、开仓补偿、部分关闭、账户漂移和旧数据恢复。
Canary 集成测试使用内存交易所替身与真实 L2，不发送网络订单。

离线检查通过不代表真实交易所链路已验证；真实测试网验证需要单独显式执行。
