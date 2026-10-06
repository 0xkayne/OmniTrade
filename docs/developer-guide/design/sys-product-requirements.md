---
status: current
authority: normative
owner: project maintainers
updated: 2026-10-06
applies_to: Omnitrade functional applications and shared execution kernel
---

# 产品与领域约束

本文档描述当前实现必须遵守的产品边界。它不是历史重构计划，也不描述尚未实现的产品愿景。

## 产品定位

Omnitrade 有套利、监控、交易日志、量化四个独立功能模块和 CLI 入口；oneFill 是量化模块中的手工协调执行功能。交易模块向公共执行内核提交明确意图；不交易的模块直接使用公共市场及存储组件。完整分层见[系统架构](sys-architecture.md)。

策略可以决定“是否交易”和“交易多少”，但协调器不负责生成交易策略。策略和 Agent 都必须通过同一条 Intent 提交路径进入执行内核。

## 唯一领域概念

| 概念 | 定义 |
|---|---|
| `Asset` | 用户侧的基础资产标识，例如 `BTC`；不绑定交易所或计价资产 |
| `Instrument` | 可交易的最小市场单元，由交易所、产品类型、基础资产和计价资产共同确定 |
| `Intent` | 一次完整交易目标；v2 含明确的 `IntentLeg` 与业务归属，旧格式保留金额拆分和逐腿覆盖 |
| `Leg` | 一个 Intent 在单个交易所上的执行单元 |
| `Plan` | Planner 根据 Instrument、Quote 和阈值得出的执行计划 |
| `LegProtection` | 每腿固定参考价和可接受执行边界；重新报价不得放宽边界 |
| `OrderRequest` / `OrderSnapshot` | 交易所层的规范化订单请求和累计成交快照；一条 Leg 可有多笔顺序原单和补偿单 |
| `NEEDS_MANUAL` | 面向用户的描述；源码中的阻断状态名称是 `ROLLED_BACK_FAILED` |

代码中的类名、字段名和状态名优先于本表中的自然语言描述。

### 概念之间的归属关系

<figure markdown="span">
  <img src="../../../assets/sys-product-requirements.svg" alt="sys-product-requirements" width="100%">
</figure>

（图源码 `docs/assets/sys-product-requirements.dot`，重新生成：`scripts/render_diagrams.sh sys-product-requirements`）

**`Intent` → `Leg` 是一对多。** v2 使用 `Intent.from_legs()` 明确 Instrument、数量、开平仓及归属；首期每 venue 一腿、同一基础资产、统一开平仓。旧格式使用 `LegConfig` 作为覆盖层。 这个结构使一个 Intent
可以跨 venue 混用 spot/perp、buy/sell 和不同杠杆——而 `Intent.product` / `side` / `leverage`
**始终是默认值，不是约束**。Spot 腿的 `leverage` 必须为 `1`，由 `Intent.__post_init__` 强制。

`Asset` 与 `Instrument` 的分工是这条链上最容易搞错的一处：用户说 `BTC`（`Asset`），
系统选出 `BTC/USDT` perp @ binance 与 `BTC/USDC` spot @ hyperliquid（两个 `Instrument`）。
**venue 原生 symbol 只活在 `Instrument` 里**，`Intent` 及更高层从来看不见它。

## 产品类型和逐腿覆盖

当前支持的产品类型为 `spot` 和 `perp`。`Intent` 的 `product`、`side`、`leverage`、`contract_type` 和 `settlement_asset` 是默认值；每条 `Leg` 可以通过 `LegConfig` 覆盖。永续默认 `linear`，币本位需显式选择 `inverse`。Binance 仅支持普通账户、单向持仓、单资产保证金；不支持交割、组合保证金和币本位跨所套利。

`position_effect` 显式区分 `open` / `close`，默认开仓。`close_all` 仅允许单腿永续平仓，此时可省略金额；`quantity_native` 指定单腿原生数量，不能与 `close_all` 同时使用，金额仍作为预算。平仓只减少现有持仓，失败时不能重新开仓。

因此，执行内核可以表达 spot/perp 或 buy/sell 方向不同的腿。现有自动套利仅使用线性永续，并按共同数量步长匹配基础币敞口。spot 杠杆必须为 `1`；oneFill 的现货卖出须显式 close，只能减少本功能拥有的库存。

交易所原生 symbol 只能在市场层和交易所适配层处理；Coordinator、策略和 CLI 使用 `Instrument`、`base`、`quote_preference` 等跨交易所概念。

## 执行顺序

`Orchestrator.submit()` 的确定顺序是：

1. 获取共享执行锁，检查幂等、未完成执行、`ROLLED_BACK_FAILED` 与历史套利人工阻断。
2. 持久化 `PENDING` Intent。
3. Planner 选择 Instrument 并估算成交、滑点、费用和 funding。
4. Validator 执行交易所和账户预检。
5. RiskValidator 执行名义金额、亏损、敞口和速率限制检查。
6. 持久化 `VALIDATED`，由 Executor 并发发单并跟踪成交。
7. 全部成交进入 `ALL_FILLED`；正常现货退出只有已确认不可交易残余时为 `RESIDUAL_DUST`；开仓部分成交进入 Reconciler 恢复基线，显式平仓失败直接阻断，不重开仓。

Planner 和 Validator 不得产生交易副作用。Executor 和 Reconciler 是唯一允许发单的协调阶段。

## Intent 终态

当前终态为：

- `ALL_FILLED`：所有腿按计划完成。
- `DRY_RUN`：预览检查结束，未发送订单。
- `REJECTED`：计划、验证或风险检查失败，未产生有效执行。
- `ROLLED_BACK`：发生部分执行，补偿成功，净敞口恢复到目标范围。
- `ROLLED_BACK_FAILED`：补偿失败，系统阻断后续 Intent，等待人工处理。
- `RESOLVED_MANUAL`：人工确认并通过 `omnitrade-quant onefill ack` 解除阻断。

任何新增状态都必须先修改状态机实现、测试和本文档，不能只在文档中创造名称。

## 持久化和安全边界

- 每次 `create_order` 调用前必须先持久化对应的 `Leg` 行。
- 每笔原单与补偿单还必须持久化独立的 OrderRow；客户端 ID 稳定，不因重试重新生成。
- `UNKNOWN` 是 Leg 的查询状态，不是拒单；恢复失败进入 `ROLLED_BACK_FAILED`。
- SQLite 保存当前状态，JSONL 保存追加式审计事件。
- `ROLLED_BACK_FAILED` 不允许自动重试或自动清除，必须人工确认。
- 风险配置来自 `config/risk.yaml`，示例必须保留顶层 `risk` 节点。
- 交易所凭据只存在于 Git ignored 的 `config/secrets.testnet.yaml` / `config/secrets.mainnet.yaml`，
  公共凭据存放于 `config/secrets.yaml`；不得写入文档、日志或测试样例。网络切换同时选择端点和凭据，不跨网络回退。

## 职责边界：不负责什么

以下按模块划分职责。oneFill 是手工执行功能，它与公共执行内核的边界不能用来限制
Omnitrade 的套利和量化模块；这些模块可以产生交易意图，再交给执行内核处理。

| 不负责 | 归谁 | 为什么 |
|---|---|---|
| 执行内核决定**是否**交易、交易多少 | 用户 / Agent / L3 套利或量化模块 | 业务决策发生在 Intent 构造之前；执行内核负责计划、校验、风控与执行 |
| 执行内核预测价格、择时 | L3 策略逻辑或外部调用方 | 公共执行内核与 oneFill 处理明确意图；量化模块可以按策略信号决定交易时机 |
| 保证盈利 | **没有任何组件** | 它保证的是**协调终局**（全部成交、已补偿、或阻断），与盈亏无关 |
| 从 `ROLLED_BACK_FAILED` 自动恢复 | 人工，经 `omnitrade-quant onefill ack` | 自动补偿本身失败了，自动再试只会掩盖问题；升级给人是设计 |
| 价格监控把告警变成订单 | 用户，或独立启动的量化实盘任务 | `price_watch` 只推告警；量化实盘任务将信号转为 Intent，经公共执行内核的校验和风控后执行 |
| 记录策略回测结果到台账 | 人，显式记一笔 | 台账记的是真实决策，不是执行引擎的副产品 |
| 跨 venue 的净额结算 | 各 venue 各自结算 | 公共执行内核协调各腿并处理补偿，不触碰 venue 之间的清算 |

**「保证协调终局」是产品承诺，不是实现细节。** 用户提交一个 Intent 后，系统必然把它推到
`TERMINAL_STATES` 中的某一个：要么全部成交，要么把已成交的部分反向压回，
要么进入 `ROLLED_BACK_FAILED` 并阻断后续 Intent——**不会有「部分成交然后没人管」的第四种结局**。
这条承诺是全部关键不变量的来源（见[系统架构](sys-architecture.md) §6）。

## 非目标

当前产品不承诺以下能力：自然语言 Agent 产品化注册、统一 HTTP API、尚未完成验收的 native
交易所高级能力、自动策略生成，以及未在源码中存在的监控配置系统。Arcus REST、WS 重连、
序列断档恢复、`userFills` 和账户仓位校验已有实现；实现存在不等于生产环境验收通过。
Hyperliquid 统一账户等非单资产模式仍不属于普通 Coordinator 永续执行范围。
[DEX 测试网验证](../../user-guide/examples/dex-testnet-validation.md)覆盖的低层交易路径，
不能外推为普通 Intent 对全部账户模式、产品与高级订单类型的支持。
