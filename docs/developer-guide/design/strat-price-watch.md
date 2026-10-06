---
status: current
authority: normative
owner: project maintainers
updated: 2026-10-04
applies_to: src/price_watch/, src/strategy/preview.py, src/market/candles.py, omnitrade-watch
---

# 价格监控与 Telegram bot

`omnitrade-watch run` 启动独立的价格监控模块：定期刷新 K 线，评估通知信号，推送到 Telegram，
同时处理订阅和手工交易日志命令。`omnitrade-watch backfill` 只填充历史行情。

监控不构造交易请求，也不调用执行内核。实际量化交易由 `omnitrade-quant` 的执行流程处理；
Telegram `/log` 仅记录已经发生的人工交易，不发送订单。

## 组件与数据流

<figure markdown="span">
  <img src="../../../assets/strat-price-watch.svg" alt="监控经注入的信号预览和日志服务协作的流程" width="100%">
</figure>

图源码为 `docs/assets/strat-price-watch.dot`，重新生成入口为
`scripts/render_diagrams.sh strat-price-watch`。

| 组件 | 职责 |
|---|---|
| `PriceWatcher` | 监控循环、行情窗口、通知文案与 Telegram 命令处理 |
| `CandleService` | 按完整标的身份获取和缓存行情，提供粗周期派生数据 |
| 注入的 `AlertEvaluator` | 消费 Bar，返回通知需要的信号字段 |
| `TelegramSender` | 推送、单独回复和拉取 bot 更新 |
| 注入的 `JournalRecorder` | 承接手工交易记录，实际由 TradeLogService 实现 |

## 功能边界与装配

`src/price_watch/contracts.py` 定义监控需要的结构型接口。`PriceWatcher` 接收
`evaluator_factory` 与可选 `journal`，不导入量化算法、注册表或交易日志内部模型。
装配层使用量化公开工厂 `create_signal_preview` 提供每个标的独立的 evaluator，并注入
日志模块的 `TradeLogService`。监控和其他 L3 模块通过明确的服务接口协作。

`SignalPreview` 内部复用 PairBand，但维护自己的虚拟持仓：买入通知按信号价记虚拟成本，
卖出通知清空虚拟持仓。它不会读取或占用真实账户持仓。量化真实执行和回测通过外部成交事实
驱动策略，监控预览的虚拟成交规则只用于通知，不代表可成交结果。

通用 Bar、CandleService、K 线聚合与时点上下文位于 `src/market/`；PairBand、策略注册表、
买卖规则及 MTF 买入过滤仍属于 `src/strategy/`。共享纯数据计算不等于将交易策略放进 L1。

运行参数由 `PriceWatchConfig` 表达，CLI 完成配置解析。标的使用 `WatchItem`，包含 symbol、
tag、market_type、quote_preference 与可选 venue；未指定 venue 时保持现有交易所优先顺序。
未设置 `--dry-run` 时必须提供 Telegram sender。参数默认值以
[CLI Reference](../../user-guide/cli/index.md) 和 `omnitrade-watch run --help` 为准。

## 行情缓存与运行流程

`PriceWatcher.run()` 先发送启动通知并启动 Telegram 指令轮询，再填充历史数据，随后循环
执行 `tick()` 和心跳。播种期间仍能处理订阅命令，单个标的处理失败不结束整个监控循环。

每次 tick：

1. 通过 CandleService 解析并刷新标的基础周期窗口。
2. 用相同的 Instrument 获取粗周期与派生序列，构造 MTF 上下文。
3. 按网络、场所、产品和原生标的隔离 evaluator；首次预热历史窗口，后续静默补入遗漏 bar
   和上一根未完成 bar 的最终修订，再评估最新 bar。历史补入不重发旧通知。
4. 使用信号字段和窗口极值生成通知，通过 Telegram sender 广播。

基础缓存 `market_candles` 按 network、venue、market_type、venue_symbol、interval 隔离；
派生序列额外保留 source_interval。监控默认永续行情不会覆盖或被量化现货行情代替。
旧的缺少身份字段的缓存表继续保留，不能无条件当成新缓存读取。

`backfill()` 逐个填充配置的播种周期；空缓存使用历史播种深度，已有数据进行增量补齐。
解析不到标的返回 `resolvable=False`，记录到本进程 `_unresolved` 缓存；暂时性抓取失败
返回 `None`，本轮跳过、下轮重试。未解析缓存也保留 venue、产品及 quote 偏好，避免同名资产互相抑制。
实际可获得的历史长度仍取决于交易所。

窗口极值用于通知展示，触发买入的窗口高点由算法排除当前 bar 后计算。MTF 使用已完成粗周期
数据；`mtf_interval` 为空时不抓取粗周期，策略买入过滤也关闭。

## 通知与 Telegram 指令

`_notify` 统一处理通知：dry-run 只写日志，否则刷新接收者并发送。接收者由配置中的 master
会话与数据库中的订阅者合并去重。启动、信号、心跳使用同一投递路径。

指令轮询使用 `getUpdates`，offset 指向上次处理的 update_id 加一，跳过重复更新；
批次失败会记录并重试，`/log` 通过稳定消息 ID 防止重放重复记账。只接受配置 master 白名单中的发送者
`message.from.id`；会话 `chat.id` 用于订阅目的地与回复。

| 命令 | 行为 |
|---|---|
| `/start`、`/subscribe` | 为当前会话添加订阅 |
| `/unsubscribe`、`/stop` | 移除当前会话订阅 |
| `/status` | 返回监控和订阅状态 |
| `/log ...` | 在私聊中提交一笔手工交易日志；群聊请求拒绝 |

`/log <symbol> <buy|sell> <qty> <price> [venue] [tag] [fee] [strategy] [reason]`
保留现有参数格式。监控解析文本、鉴权并调用注入的日志服务；TradeRecord 构造、持久化及
人工买卖记录的盈亏配对由日志模块负责。它与 `omnitrade-journal` 使用同一套人工记录服务，
不将 L2 的自动成交导入手工台账。详见[交易日志](strat-trade-log.md)。

## 停机和验证

循环正常退出、失败或取消时都会取消并等待指令轮询任务结束；CLI 负责在其停止处理流程中发送停止通知。
Telegram 请求设有超时，只有 HTTP 成功且 API 明确接受才报告发送成功；日志不包含 bot token
或原始错误响应。通知为尽力投递，失败会记录，但不提供持久通知队列。dry-run 不轮询 bot。
`PriceWatcher.close()` 关闭由本次装配持有的交易所连接与存储。

`src/price_watch/` 包含 watcher、window、telegram 和 contracts。相关测试位于
`tests/price_watch/`，覆盖注入的 evaluator、行情到通知流程、播种和周期隔离、订阅权限、
私聊日志及格式错误。共享缓存的网络/产品身份隔离另由
`tests/market/test_candle_cache.py` 验证。
