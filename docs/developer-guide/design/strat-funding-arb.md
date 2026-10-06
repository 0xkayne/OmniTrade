---
status: current
authority: normative
owner: project maintainers
updated: 2026-10-04
applies_to: src/arbitrage/funding/ and omnitrade-arb funding commands
---

# 资金费率套利

> 第 1–6 节记录的是**为什么**这么做：从「吃费率差」到「premium 均值回归」的模型推导。
> 第 7 节记录的是**代码怎么落地**这套模型。判断当前行为以第 7 节和源码为准。

当前扫描与执行仅选择线性永续；Binance COIN-M 反向合约不进入候选或自动执行。
手动 COIN-M 订单属于独立的 [Binance 执行路径](base-binance-integration.md)。

## 1. 资金费率的本质

资金费率不是独立的价格信号，而是**永续合约价格偏离现货价格的校正机制**。

```
funding_rate ≈ perp_mark_price - spot_price   (简化形式)

perp > spot → rate > 0 → 多头付费给空头 → 抑制做多, 激励做空 → perp 价格被压回
perp < spot → rate < 0 → 空头付费给多头 → 抑制做空, 激励做多 → perp 价格被抬回
```

**费率是均值回归的。它的存在就是为了消灭自身。** 如果你今天看到一个 0.10% 的正费率，它正在被设计成会趋向于 0。

## 2. 为什么"吃费率差"赚不到钱

### 旧模型（仅用于解释当前决策）

```
profit = spread × notional × time - fees - slippage

假设: 双边交易所同时、对称地产生 funding 收益
```

### 为什么错

Funding 是**离散结算**的，不是连续累加：
- Hyperliquid: 每小时结算一次
- Binance: 每 8 小时结算一次
- 提前平仓 → 0 funding（没有按比例分配）

**不同步结算 → 时序风险：**

```
t=0:    HL rate=-0.05%, Binance rate=+0.03%, spread=0.08%
        开仓: long HL + short Binance

t=1h:   HL 结算, 收到 0.05%
        HL 新费率 = +0.01%（费率差消失）
        平仓: Binance 0 funding + 双边手续费
```

在这种场景下：
- HL 收入 = +0.05%
- Binance 支出 = 0
- 手续费 = 0.20%（5bp taker × 4 trades）
- **净亏损 = -0.15%**

日常的 0.05-0.10% funding spread 根本无法覆盖双边手续费。

## 3. 真正的利润来源: Premium 均值回归

当两个交易所的 perp 出现异常的 premium 偏离时，套利机会才出现。

```
正常状态: Binance BTC perp premium ≈ HL BTC perp premium ≈ 0%
异常状态: Binance +0.50%, HL -0.30% → spread = 0.80%
```

**这不是在赌 funding rate 差会持续，而是在赌 premium 会回归到均衡水平。**

### 利润分解

```
net_profit = funding_collected + premium_convergence_pnl - fees - slippage

其中:

premium_convergence_pnl = (premium_A_initial - premium_A_final) × direction_A
                        + (premium_B_final - premium_B_initial) × direction_B

当 premium 回归到均值:
  - long HL (premium=-0.30%): HL perp 价格上升 → +0.30%
  - short Binance (premium=+0.50%): Binance perp 价格下跌 → +0.50%
  - convergence_pnl = 0.30% + 0.50% = 0.80%

加上 funding:
  - HL 结算 1h: +0.30%
  - 总收益 = 0.80% + 0.30% = 1.10%

扣除成本:
  - fees = 0.20%
  - net = 1.10% - 0.20% = 0.90% ✓
```

### 什么情况下会出现这种大 spread

- 某个交易所出现流动性危机（大量强制平仓推高/压低 perp 价格）
- 市场剧烈波动时不同交易所反应速度不同
- 大户在单个交易所大额开仓导致短期 premium 偏离
- 某个交易所的做市商暂时下线

这些事件发生的频率不高，但一旦发生，spread 足够大就能覆盖所有成本。

## 4. 正确的策略框架

### 不是"持续吃费率差"

不要期望每天每个币种都有套利机会。正常市场条件下确实没有。

### 而是"异常检测 → 均值回归下注"

1. **持续监控 premium index**（perp mark price vs spot index price）— 这是领先指标
2. **当某个交易所出现显著偏离时触发信号**（例如 premium > 0.3% 或 < -0.3%）
3. **开对冲仓位**: long discount venue + short premium venue
4. **当 premium 回归到均衡水平时平仓**: 赚 convergence_pnl + 期间收到的 funding
5. **在首次结算后评估**: 如果 spread 已消失 → 平仓。如果还在 → 继续持有

### 关键指标: Premium Index（而非 Funding Rate）

| 指标 | 性质 | 为什么重要 |
|---|---|---|
| Funding Rate | 滞后指标（基于过去的 premium） | 告诉你过去发生了什么 |
| Premium Index | 领先指标（当前的市场定价偏差） | 告诉你现在发生了什么 |
| Next Funding Time | 结算时间 | 告诉你什么时候必须决策 |

Funding rate 是 premium 的滞后表示。Premium index 才是实时信号。当 premium 偏离时，funding rate 还没变，但套利窗口已经打开了。

## 5. 盈利充分条件

在下面的条件下，套利是确定盈利的:

```
条件 1: funding_rate_A 和 funding_rate_B 的方向必须相反
        （一个正一个负，意味着存在 cross-venue divergence）

条件 2: abs(premium_A) + abs(premium_B) > 2 × (fee_A + fee_B)
        （premium 回归的收益足以覆盖双边 4 笔手续费）

条件 3: 开仓前确认两个 venue 的 perp 都在正常交易中
        （避免在一方做市商缺失时开仓）
```

当这三个条件同时满足时：
- 即使 funding rate 在开仓后立刻消失，premium mean-reversion 的收益也足以 cover 所有成本
- 策略不依赖时间（不需要等 8 小时），只依赖价格的正常回归

## 6. 实践考量

### 为什么不总是有这种机会

- 市场大部分时间是有效的，cross-venue premium divergence 很小（< 0.05%）
- 当出现大 divergence 时，专业做市商和高频交易者会比我们更快
- 我们的优势是：可以坐等（HF 有资金成本）、可以跨 CEX（HF 通常只在一个交易所做市）

### 什么事件会创造机会

| 事件类型 | 典型 spread | 持续时间 | 频率 |
|---|---|---|---|
| 大户单边开仓 | 0.1-0.3% | 几分钟到几小时 | 每天数次 |
| 交易所限价单失衡 | 0.2-0.5% | 数十分钟 | 每周数次 |
| 强制平仓潮 | 0.5-2.0% | 几分钟 | 每月数次 |
| 极端波动 | 1.0-5.0% | 数分钟到数小时 | 每季度 |

## 7. 实现与执行边界

资金费率套利属于 L3 的 `src/arbitrage/funding/`，通过 `omnitrade-arb funding` 启动。
扫描可以直接读取 L1 的市场组件；真实交易通过注入的 L2 `Orchestrator` 完成。

<figure markdown="span">
  <img src="../../../assets/strat-funding-arb.svg" alt="Omnitrade 资金费率套利：扫描、等量对冲与公共执行内核" width="100%">
</figure>

图源码为 `docs/assets/strat-funding-arb.dot`，执行
`scripts/render_diagrams.sh strat-funding-arb` 重新生成。

### 7.1 扫描与收益判断

`FundingRateMonitor.scan_once(base_filter)` 负责配对、费率刷新、比较和快照保存：

1. `PairMatcher` 选择同网络、同基础资产、不同交易所的可交易线性永续。
2. `FundingRateCache` 刷新候选合约费率，`FundingRateComparator` 计算方向和成本后的预期收益。
3. 将结果作为 `FundingSpread` 返回，并写入 `funding_rate_snapshots`。

`FundingRateMonitor.run_loop` 只运行扫描。CLI 的 `scan` 命令负责展示结果，
不会创建交易请求。

比较器先排除同方向费率，再估算保守的 premium 收敛收益、较早结算的 funding 和双边交易成本。
`spread = rate_b - rate_a`，正值对应做多 a、做空 b；负值对应相反方向。
年化值仅用于展示与排序。缺失 premium 输入按零处理，模型此时只比较 funding 与成本。
当前 funding 收益仅计入做多的一侧先结算的情况；空头先结算时按零估算。这是现有策略的
保守筛选规则，不代表该侧实际不会收到资金费；完整结算现金流与 premium 数据接入需要独立设计。
这些都是机会估算，实际执行数量、成交价格和持仓来自 L2 的执行事实。

### 7.2 决策循环与数量

`AutoArbRunner` 每轮先修复 L2 已完成而业务记录尚未写入的持仓，再检查退出条件，最后寻找新机会。
运行期间持有共享账本的资金费率程序锁，防止不同进程以重叠的基础资产过滤条件重复推进业务。

退出检查仅处理 `base_filter` 范围内的持仓，使用网络、原生合约及结算资产均匹配的最新 spread。
候选消失、预期收益不再为正、盈利方向与原持仓相反，或费率差小于 `exit_spread_pct` 时请求平仓。
当一轮没有任何扫描结果时保留现有持仓，等待后续扫描，不把数据缺失当成成功退出。
入场仍受 `min_spread_pct`、
`max_positions` 和同基础资产已有持仓的限制。

开仓不再将总美元金额简单地平均分配给交易所。`match_arb_quantity` 在双方数量步长对应的
共同基础资产数量网格上向下取整，并考虑原生合约乘数。使用当前报价与 0.5% 价格保护范围
计算每腿预算，保证所选数量不超过任一腿的预算；共同数量不足最小数量或名义金额时拒绝。

同一基础资产在两所价格不同时，两腿的美元价值可以不同，基础资产敞口必须相等。
执行请求使用 `Intent.from_legs` 和精确的 `quantity_native`，L2 会再次校验行情、数量、
持仓和执行保护条件。

### 7.3 交易请求与结果

| 操作 | L3 提交的内容 | 业务状态变更条件 |
|---|---|---|
| 开仓 | 已解析的两个 `Instrument`、相反方向、匹配的原生数量、`position_effect="open"` | 仅 `ALL_FILLED` 才登记 `OPEN` |
| 平仓 | 从 L2 所有权账本读取实际持仓，提交对应减仓数量及 `position_effect="close"` | 仅 `ALL_FILLED` 才登记 `CLOSED` |
| 预演 | `ArbConfig.dry_run=True` 时仅记录决策 | 不发送交易请求，不生成真实持仓 |

拒绝、预演、补偿完成或未知结果都不会伪造已开仓。开仓失败由 L2 补偿回执行前基线；
平仓失败保留已减少的数量并遵守公共阻断规则，不能通过反向开仓恢复旧仓位。

所有请求使用 `owner="arbitrage.funding"`，任务标识由网络、基础资产和交易所组合组成，
不随进程重启变化。业务持仓保存 L2 Intent 与腿的引用，不另建订单发送、成交确认或补偿机制。

### 7.4 持仓记录与重启

`HedgedPositionManager` 管理 `hedged_positions` 中的业务记录：

- 方向按实际多头和空头交易所记录，包括反向信号。
- 从已持久化的 L2 执行上下文重建完整 `Instrument`，保留网络、原生符号、结算资产和数量单位。
- 开仓已成功但业务写入中断时，从相同任务的已完成执行和所有权账本恢复关联，不重复开仓。
- 平仓已成功但业务写入中断时，按确定的关闭 Intent 关联修复业务状态。
- 旧记录缺少执行上下文，或所有权数量仍有未知状态时，要求显式恢复；不能猜测网络、合约或数量。
- 恢复开仓关联前核对真实合约、多空方向及匹配的基础资产数量；单腿缺失、零数量、未完成请求、
  不确定库存或残余 dust 均要求显式恢复，不能仅凭历史 `ALL_FILLED` 重建成功持仓。

订单、成交、费用、补偿和阻断的权威事实属于公共 L2 账本；资金费率快照与持仓周期属于本功能。
`omnitrade-arb funding positions` 展示业务持仓，公共执行管理通过
`omnitrade-quant onefill` 查询和恢复相关 Intent。

## 8. 实现位置与验证

| 位置 | 职责 |
|---|---|
| `src/arbitrage/funding/monitor.py` | 扫描、费率刷新、比较与快照保存 |
| `src/arbitrage/funding/comparator.py` | 机会方向、收益和成本估算 |
| `src/arbitrage/funding/runner.py` | 入场退出决策、构造 L2 请求 |
| `src/arbitrage/funding/position_manager.py` | 业务持仓关联及重启修复 |
| `src/arbitrage/sizing.py` | 线性永续的共同数量网格和预算匹配 |

`tests/arbitrage/funding/` 验证结果到业务状态的映射、实际所有权平仓、方向以及业务写入中断后的恢复；
`tests/arbitrage/test_sizing.py` 验证异价、不同原生乘数、最小交易量和反向合约拒绝。
公共执行可靠性由 `tests/coordinator/` 验证。
