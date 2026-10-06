---
status: current
authority: normative
owner: project maintainers
updated: 2026-10-06
applies_to: src/trade_log/ and omnitrade-journal
---

# 交易台账

手工交易台账是用户自己的**逐笔交易流水**，用于事后复盘和策略分析。

它和 Omnitrade 公共执行内核的 Intent 体系**没有关系**：一笔台账不代表系统发过单，系统发过的单也不会
自动出现在台账里。没有任何自动推导——要记就显式记一笔。这个边界是刻意的：
台账记录的是用户的真实决策（含理由、标签），而不是执行引擎的副产品。

## 组件与数据流

<figure markdown="span">
  <img src="../../../assets/strat-trade-log.svg" alt="strat-trade-log" width="100%">
</figure>

（图源码 `docs/assets/strat-trade-log.dot`，重新生成：`scripts/render_diagrams.sh strat-trade-log`）

CLI 和 Telegram 都调用 `TradeLogService`，由服务校验、保存和返回 `TradeRecord`。
监控只依赖结构型 `JournalRecorder` 接口；L4 装配注入日志服务，L3 模块不互相导入。
日志服务拒绝非正或非有限数量/价格、无效费用及非有限盈亏；时间戳须包含时区并统一为 UTC。
导出结果为 `TradeExport`。

### 不负责什么

| 不负责 | 归谁 |
|---|---|
| 从 Intent/Leg 自动推导交易记录 | **没有任何组件** —— 边界是刻意的，见上文 |
| 判断一笔交易是否盈利 | 只做同标的、场所、数量且时间不晚于卖出的未匹配买入配对，不做策略评价 |
| 读取 `orders` / `legs` 表 | 台账与执行内核的表完全隔离 |
| 导出格式的业务含义 | `export.py` 只保证列顺序，不解释列 |

## 数据模型：`TradeRecord`

`src/trade_log/models.py`。一笔记录对应**一个订单**：

| 字段 | 说明 |
|---|---|
| `symbol`、`side`（`buy`/`sell`）、`qty`、`price` | 必填 |
| `venue`、`tag`、`fee_usd`、`pnl_usd`、`strategy`、`reason`、`note` | 可选 |
| `id` | 默认 `uuid4().hex` |
| `ts` | ISO 时间戳，默认当前时间（`__post_init__` 填充） |

`notional_usd()` 由 `qty * price` 派生，**不单独存储为字段**，`to_dict()` 会把它加进
序列化结果里。`from_dict()` 是反向构造。

`tag` 与 `config/watchlist.yaml` 里的标的分类对应（见[价格监控](strat-price-watch.md)），
所以台账可以按分类聚合；`strategy` 和 `reason` 是自由文本。

## 落盘

写的是 `trades` 表（见[持久化层](base-persistence-layer.md)），入口是
`PersistenceStore.record_trade(...)`。

`TradeLogService` 对卖出查找同 symbol、同 venue、同数量且成交时间不晚于卖出的最近一笔
未匹配买入。配对关系记在 `matched_buy_id` 列；买入费用与卖出费用一起进入估算：

```
pnl = (卖出价 - 买入价) * 数量 - 卖出手续费 - 买入手续费
```

显式 `pnl_usd` 保留原值，符合条件的买入仍被占用，避免之后再次配对。没有完全匹配的买入
时，未填写的 PnL 保持 `None`；不自动分摊部分成交或跨场所库存。未填写费用按零估算，
自动 PnL 属于人工台账估算，不等同于 L2 已确认执行损益。

查找、配对和插入在同一个 `store.transaction()` 中完成，并发进程不能重复占用同一买入。
L1 只按调用者条件读写行，不解释盈亏。显式 ID 重放相同事实返回原记录；不同事实使用同一
ID 会被拒绝，不覆盖已有记录。Telegram 以会话及消息身份生成稳定 ID，重试不会重复记账。

## 两个写入方

同一张表、同一个 `TradeLogService.record` 入口，两个写入路径：

| 入口 | 场景 |
|---|---|
| `omnitrade-journal record` | 命令行逐笔录入，参数最全 |
| Telegram `/log` | 手机上快速记一笔；**仅私聊可用** |

Telegram `/log` 的参数位置固定，可选项比 CLI 少（没有 `--pnl`/`--note`/`--ts`），
解析实现在 `PriceWatcher._log_trade`（见[价格监控](strat-price-watch.md)）。
`sell` 时回执里会带上自动算出的 pnl。

## 读取与导出

`src/trade_log/export.py` 定义导出列的固定顺序 `FIELDS`
（`id, ts, venue, symbol, tag, side, qty, price, notional_usd, fee_usd, pnl_usd, strategy, reason, note`）：

- `to_csv(rows)` — `DictWriter`，未知键忽略、缺失键留空；
- `to_json(rows)` — 缩进 JSON，`ensure_ascii=False`，中文 `tag`/`note` 不会被转义。

CLI：

- `omnitrade-journal list [--tag T] [--limit N] [--json]` — 按时间倒序列出；
- `omnitrade-journal export [--format csv|json] [--out FILE] [--tag T]` — 导出，不传 `--out`
  就打到标准输出。`--out` 写文件时用 UTF-8。

导出不复用 `trades list` 的 `--limit`（固定取全量），所以全量导出不会被默认的 200 行截断。

## 模块位置

| 文件 | 内容 |
|---|---|
| `src/trade_log/models.py` | `TradeRecord` |
| `src/trade_log/export.py` | `FIELDS`、`to_csv`、`to_json` |
| `src/cli/journal.py` | `omnitrade-journal record` / `list` / `export` |
| `src/price_watch/watcher.py` | Telegram `/log` 解析 |
