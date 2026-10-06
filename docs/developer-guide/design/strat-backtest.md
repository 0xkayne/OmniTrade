---
status: current
authority: normative
owner: project maintainers
updated: 2026-10-04
applies_to: src/strategy/backtest/, src/strategy/base.py, src/market/candles.py, omnitrade-quant backtest run
---

# 量化回测

`omnitrade-quant backtest run` 是量化模块的历史模拟入口，与真实执行共用
`Strategy.on_bar(bar, position)` 和 `PairBandStrategy`。策略读取实际模拟持仓生成信号，
组合实际成交后才改变数量、平均成本与最近成交时间；产生信号本身不会开仓。

回测使用 L1 的行情与持久化组件，不经过真实交易执行内核，不提交订单。与价格监控共用算法
不代表三者必然产生相同信号：监控预览按信号价维护虚拟持仓，回测受下一根开盘价、滑点、费用
和现金限制影响，真实执行则由 L2 返回的实际成交决定持仓。

## 组件与数据流

<figure markdown="span">
  <img src="../../../assets/strat-backtest.svg" alt="按时间驱动并向策略反馈模拟持仓的回测流程" width="100%">
</figure>

图源码为 `docs/assets/strat-backtest.dot`，重新生成入口为
`scripts/render_diagrams.sh strat-backtest`。

| 组件 | 职责 |
|---|---|
| `BacktestDataLoader` | 从共享行情组件加载各标的基础周期和粗周期数据 |
| `BacktestEngine` | 合并全局时间线，安排下一根开盘成交，再评估当前 bar |
| `Strategy` / `PairBandStrategy` | 读取 Bar 和 StrategyPosition，生成买卖建议 |
| `Portfolio` | 维护共享现金、模拟成交、费用、持仓及净值 |
| `compute_metrics` | 从实际模拟成交与净值曲线计算指标 |

CLI 先创建组合，再调用 `BacktestEngine.run(data, portfolio)`；返回的事件已经执行过，不能
在 CLI 中再循环提交给组合。引擎的 `portfolio` 属性保存本次运行的组合结果。

## 数据加载与缓存边界

`BacktestDataLoader.load(watchlist)` 的结果以完整标的身份作为键，包含 `base`、`coarse`、
`derived` 与供排序使用的 `instrument_key`。基础数据解析到具体 Instrument 后，粗周期和
派生数据继续使用这个 Instrument，避免将不同交易场所或产品的数据合并成同一个序列。
加载开始时固定截止时间，仅返回已经完成的基础 K 线；尚在形成的 K 线保留在缓存中待后续更新。

`src/market/candles.py` 的 `CandleService` 负责增量填充。`market_candles` 的身份包含
network、venue、market_type、venue_symbol、interval；派生序列再包含 source_interval。
现货与永续、主网与测试网以及不同基础周期派生出的粗周期数据因此互相隔离。

历史 `watch_candles` 和 `derived_candles` 缺少完整身份，不会自动成为新缓存数据。它们保留在
原表；需要重新拉取，或由操作者明确指定缺失的网络、产品和标的身份后导入。导入不覆盖已经
存在的新缓存。回测不写真实交易状态，行情填充仍会更新上述缓存。

## 时间与成交顺序

`BacktestEngine` 为所有标的构造一个全局时间线，每个时间点执行以下顺序：

1. 对上一根 bar 已产生的待执行信号，按当前 bar 开盘价和不利方向滑点尝试成交。
2. 相同时间的多个标的按完整标的身份稳定排序，依次使用共享现金；输入字典顺序不影响结果。
3. 将实际模拟成交后的持仓数量、平均成本、最近成交时间组成 `StrategyPosition`。
4. 将当前 bar 和持仓传给策略；新信号只安排到该标的下一根 bar 的开盘。
5. 更新全部已观测价格并记录组合净值。

这样，现金不足而跳过的买入不会产生虚假持仓，后续策略仍然看到空仓；止盈门槛使用实际
模拟买入成本，而非前一根信号价。先独立生成每个标的的全量信号、再合并给组合执行的方式
无法反馈这些事实，因此不再作为回测流程。

### 无前视约束

- 当前收盘产生的信号只在下一根开盘尝试成交；最后一根没有下一根，信号不成交。
- 决策时刻为当前 bar 开盘加配置的 `timeframe`；缺失 K 线不会把下一条数据的时间提前用于冷却判断。
- 买入价乘 `1 + slippage_pct`，卖出价乘 `1 - slippage_pct`。
- 窗口高点排除当前信号 bar；MTF 上下文只使用该时点已完成的粗周期 bar。
- 每个标的输入时间必须严格递增，重复或逆序数据直接报错。

MTF 的聚合、时点上下文属于 `src/market/mtf.py`；“下降趋势不买入”的策略规则由
`src/strategy/mtf.py::make_buy_prefilter` 提供。数据计算与交易判断分开维护。

## 组合与指标

组合按 `per_trade_usd` 固定金额买入；现金必须同时覆盖成本和手续费，否则跳过整笔买入。
卖出时使用该模拟组合自己的全部持仓。费用影响现金，成交影响持仓，行情更新影响净值。
`equity()` 为现金加当前价格下的持仓市值，净值曲线在成交及每个时间点更新。

`compute_metrics` 输出初始资金、期末净值、收益率、已实现盈亏、成交数、卖出数、胜率、
盈亏比、平均盈亏和最大回撤。胜率等以卖出成交统计；无亏损且有盈利时盈亏比为 `inf`。
买入费用计入平均持仓成本，卖出盈亏再扣卖出费用；两侧费用各计一次，完整平仓后的
`realized_pnl` 与现金相对初始资金的变化一致。最大回撤以初始资金作为起始峰值，包含首次成交费用。

## 入口、实现和验证

入口 `omnitrade-quant backtest run` 支持表格和 `--json` 输出，参数见
[CLI Reference](../../user-guide/cli/index.md)。数据加载、引擎、组合和指标位于
`src/strategy/backtest/`。

验证位于 `tests/strategy/backtest/`：下一根开盘、末根丢弃、MTF 时点正确性、滑点、
真实模拟成本反馈、现金不足无虚假持仓以及相同时间的稳定现金分配。
共享行情与身份隔离测试位于 `tests/market/candles/` 和 `tests/market/test_candle_cache.py`。
