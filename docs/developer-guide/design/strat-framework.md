---
status: current
authority: normative
owner: project maintainers
updated: 2026-10-04
applies_to: src/strategy/, src/market/bars.py, src/market/mtf.py, src/market/candles.py, omnitrade-quant
---

# 量化策略框架

`src/strategy/` 是 Omnitrade 四个 L3 功能中的量化模块，包含真实策略执行、回测和 oneFill
手工执行功能。资金费率与价差套利属于独立的 `src/arbitrage/`，监控属于 `src/price_watch/`，
人工日志属于 `src/trade_log/`，不再统一归入 strategy 包。

量化模块负责判断何时交易和希望持有多少；真实交易交给 L2。`StrategyRunner` 将策略信号
转换为 `Intent.from_legs(...)` 请求，`OneFillService` 将手工请求交给同一个执行内核。
回测和监控信号预览使用各自的模拟成交，不提交真实订单。

## 组件与调用边界

<figure markdown="span">
  <img src="../../../assets/strat-framework.svg" alt="量化执行、回测和信号预览共用决策契约" width="100%">
</figure>

图源码为 `docs/assets/strat-framework.dot`，重新生成入口为
`scripts/render_diagrams.sh strat-framework`。

| 能力 | 所属模块与职责 |
|---|---|
| 策略契约、PairBand、注册表、MTF 买入规则 | 量化 L3，表达买卖判断 |
| StrategyRunner | 量化 L3，将信号映射到 L2，并保存任务进度 |
| BacktestEngine / Portfolio | 量化 L3，按时间执行模拟成交并反馈模拟持仓 |
| SignalPreview | 量化公开服务，产生通知信号并维护独立虚拟持仓 |
| Bar、CandleService、K 线聚合及 MTF 上下文 | L1 market，表达观测与数据访问 |
| Intent、订单确认、补偿、执行持仓归属 | L2，提供公共执行事实和保护 |

价格监控经自己的结构型接口接收注入的 evaluator，不导入量化内部算法或注册表。
Telegram `/log` 同样经注入的日志服务处理，监控不构造日志领域模型。
服务由入口装配，四个 L3 保持独立的业务流程。

## 策略契约与执行反馈

中立行情类型 `Bar` 定义在 `src/market/bars.py`，携带 OHLC、时间和时点上下文。
`src/strategy/base.py` 定义量化使用的三个类型：

| 类型 | 含义 |
|---|---|
| `StrategyPosition` | 调用方已确认的持仓数量、平均成本、最近有效成交时间 |
| `Signal` | direction、参考价格、触发价及用于解释信号的 metadata |
| `Strategy` | `reset()` 清窗口，`on_bar(bar, position)` 返回 Signal 或 None |

一个策略实例对应一个具体标的。实例保存窗口等计算状态，**持仓事实由调用方提供**。
产生买入信号不等于已买入，拒绝和未成交不能在策略中建立持仓；止盈参考实际持仓成本。
`StrategyPosition` 为不可变值，策略不能通过修改它制造成交。

`buy_prefilter` 是可选的 `Callable[[Bar], bool]`。当前 `make_buy_prefilter` 读取
`coarse_trend`，下降时阻止买入；空配置关闭过滤，缺少上下文或中性趋势保留现有放行规则。
这条买入政策留在量化模块；L1 只提供聚合和时点正确的趋势数据。

## 注册与 PairBand

`register_strategy` 按类的 `name` 注册；`get_strategy(name, **params)` 每次构造新实例；
`list_strategies()` 列出已注册名称。注册表通过惰性导入 `algos` 加载内置实现，算法注册
仍在量化包内部完成。

PairBand 在最近 `window_days` 内维护历史窗口，排除当前 bar 的 high 后计算参考高点：
窗口高点使用单调队列维护；过期数据及当前 K 线的修订不会留下虚假的历史高点。

- 外部持仓为空，价格达到配置回撤阈值且买入过滤允许时，返回买入建议。
- 外部持仓非空，价格达到实际平均成本对应的止盈阈值时，返回卖出建议。
- 冷却时间由外部最近成交事实决定；监控预览则提供虚拟成交时间。

底层 `evaluate_band` 仍使用 BandState 表达规则。PairBand 每次从外部持仓创建临时
BandState，不将信号导致的临时状态保存为下一次真实持仓。`decision_ts` 上下文使执行环境
可以按实际决策时刻判断冷却；没有该字段时使用 bar 时间。

## 真实执行与恢复

`StrategyRunner` 首期执行 `pair_band` 现货仅做多：按配置固定美元金额买入，卖出自己任务
的实际可交易数量。标的必须明确给出 Instrument，读取行情不会自动切换到另一交易所。
`StrategyRunConfig` 默认 `execute=False`；CLI 需要显式 `--execute` 才启用真实交易，主网
还须显式选择相应网络。

任务由稳定 `task_id` 标识，`run_id` 只标识一次进程运行。任务持久状态包含配置和账户身份
指纹、各标的处理位置、最近成交时间及待完成请求。配置指纹不匹配时拒绝复用任务状态；
持仓未清理时不能通过新建任务取得旧任务持仓。
已完成请求的冷却起点使用 L2 持久化的完成时间；重启查询不会把冷却起点重设为查询时刻。

执行顺序：

1. 获取任务锁，加载持久状态；常驻 run 在整个生命周期持锁，单次 tick 同样受锁保护。
2. 若存在待处理请求，先查询它；远端尚无记录时使用持久请求和相同 intent_id 重放。
3. 已知完成、拒绝、完整补偿或人工解决后更新处理位置；未知、未完成和阻断状态保留待处理
   请求，停止新的策略决策。
4. 用历史数据预热窗口，只对最新的已完成 bar 作出新交易判断；停机期间的历史信号不补单。
5. 在提交 L2 前保存请求决定；intent_id 由任务、完整标的身份及 bar 决定，重启不会生成另一个单号。
6. 从 L2 的任务持仓事实继续判断。残余 dust 独立保留原任务归属，不充当可交易数量，原任务
   可继续下一次买入；不能让其他任务接管。

同一根已完成 bar 最多处理一次。拒绝后下一根可重新判断，未知订单必须先恢复；执行保护
与人工处置继续遵循[交易执行可靠性](base-execution-reliability.md)。

预演使用独立的 `quant-preview` 任务空间和虚拟持仓，不调用 L2 submit，不占用真实账户
持仓，也不推进 `quant` 实盘任务的处理位置。

## 回测与监控复用

回测使用相同的策略契约，Portfolio 在下一根开盘实际模拟成交后反馈持仓，现金不足仍为空仓。
所有标的共享一条按时间排序的执行循环，详情见[量化回测](strat-backtest.md)。

`create_signal_preview` 构造 SignalPreview：监控给它 Bar，它内部使用独立虚拟持仓调用
PairBand，按信号价推进虚拟成交。其输出满足监控本地 `AlertEvaluator` / `WatchSignal`
接口。它不接收真实交易资源，不能因为出现通知就修改实盘持仓。详情见
[价格监控与 Telegram](strat-price-watch.md)。

## 共享行情与验证

CandleService 和时点数据计算位于[市场层](base-market-layer.md)，完整 Instrument 身份
隔离现货/永续、网络和交易场所；派生序列额外区分源周期。历史缺少身份的缓存必须显式导入
或重新拉取，不在量化运行时猜测。

`tests/strategy/` 验证契约、算法、成交反馈、实际执行拒绝、任务重启、未知阻断、预演隔离、
任务互斥与回测。真实 L2 配合 mock 交易所的往返测试还核对重启不重复下单、卖出只使用任务
持仓且保留账户中既有资产。架构测试验证 L1 无交易策略导入及监控无量化内部依赖。
