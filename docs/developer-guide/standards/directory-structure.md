---
status: current
authority: normative
owner: project maintainers
updated: 2026-10-06
applies_to: src/ 全部分包与模块；tests/ 的目录对应关系
---

# 代码目录结构规范

本文档定义 `src/` 的目标目录层级，以及每个目录允许收什么、禁止收什么。命名规则见[命名规范](naming-conventions.md)；与具体目录和名字无关的编码原则见[编码规范](code-standards.md)。

本文定义已确认的目标边界。新增模块时必须同步更新 §4 的目录树，
并确认 §3 的依赖表仍然成立。

## 1. 为什么需要层级

`src/` 的问题不是"文件放得不好看"，而是**从目录看不出谁依赖谁**。判断一个新模块该放哪里、一次改动会波及哪些包、哪些代码能安全删除，都应该只看目录就能回答。

因此本文档的每条规则都服务于三个可回答的问题：

1. 这个模块属于哪一层？
2. 它被允许依赖谁，被谁依赖？
3. 删掉它会不会波及别处？

## 2. 这些规则解决什么问题

分层不是审美问题。目录看不出依赖方向时，三个判断都会失准：新模块该放哪、一次改动会波及谁、
哪块代码能安全删除。

重构前 `src/` 有两组真实的**循环依赖**，它们是本规范大部分规则的由来：

- `market ↔ exchange`：市场层要 `NetworkType`，交易所层要 `Instrument`。解法是把 `NetworkType`
  放进 `market/`（它本来就是 `Instrument` 的字段），并让 `exchange → market` 成为唯一方向。
- `market ↔ persistence`：`InstrumentRegistry` 要 `PersistenceStore` 做缓存，而 `PersistenceStore`
  又要构造 `Instrument`。解法是 §5.3 的"只存不译"：持久化只读写列，转换归 `market/registry.py`。

另外 `src/core/` 曾同时装着全项目最被依赖的抽象和 1579 行只有上一代入口使用的引擎，
使一个应该最先被信任的包看起来"动不得"。结论写进了 §5.1：包的职责必须能用一句话说完。

## 3. 分层模型

依赖方向自下而上。**同一层的包之间不得互相导入，除非本表显式允许。**

```text
L4  cli/             四个独立 CLI，参数、装配与展示
L3  arbitrage/       funding/ 与 spread/ 套利业务
    price_watch/     价格监控与 Telegram
    trade_log/       人工交易日志
    strategy/        量化执行、回测与 oneFill
L2  coordinator/     唯一真实订单执行、确认、撤单与恢复边界
L1  market/          市场对象、行情、K 线与中立计算
    persistence/     行存储，不解释业务语义
L0  exchange/        交易所适配器
X   observability/   横向指标与日志
```

**允许的跨包依赖**（且仅限这些）：

```text
cli          → strategy, arbitrage, price_watch, trade_log, coordinator, market, persistence, exchange, observability
strategy     → coordinator, market, persistence, observability
arbitrage    → coordinator, market, persistence, observability
price_watch  → market, persistence, observability
trade_log    → persistence, observability
coordinator  → market, persistence, exchange, observability
market       → persistence
exchange     → market, persistence
persistence  → （无业务依赖）
```

L3 功能之间不直接导入。监控需要的信号预览和日志接口通过结构型协议定义，由 CLI
装配注入量化公开工厂及日志服务。真实订单发送、确认与撤单不能通过注入的适配器绕过 L2。

`exchange → market` 是唯一一处"下层导入上层"却合法的情况：适配器的职责就是把 venue 的原始市场数据**构造成领域对象**（`CCXTExchange.list_markets()` 产出 `Instrument`），这是端口-适配器方向。

**反过来 `market → exchange` 一律禁止。** 市场层只能对 exchange 做鸭子类型调用（例如 `QuoteFetcher` 只调 `exchange.fetch_*`，不导入其类型），需要类型标注时在本层声明 `Protocol`。

## 4. 目标目录树

```text
src/
  cli/                 # 四个入口、共享配置与装配、程序化边界
    common.py          # 全局选项、终端输出与退出码
  arbitrage/
    funding/           # 资金费率套利
    spread/            # 价差套利；执行由 L2 提供
    sizing.py          # 双腿共同数量决策
  price_watch/         # 监控、Telegram 与注入接口
  trade_log/           # 记录模型、应用服务及导出
  strategy/
    base.py            # Strategy、Signal、StrategyPosition
    registry.py        # 策略注册
    algos/             # 策略实现
    signals/           # 纯交易判断
    backtest/          # 历史回放与模拟组合
    onefill/           # 手工交易应用逻辑
  coordinator/         # Intent、执行计划、订单生命周期、库存与恢复
  market/              # Instrument、Bar、行情/K 线、聚合与缓存
  persistence/         # 表、增量迁移、行和存储接口
    transactions.py    # 同连接操作串行化及可重入事务
  exchange/            # CCXT/native 适配器与 MockExchange
  observability/       # 日志与指标
```

目录内文件以实际职责命名；公开契约登记于命名规范，当前文件清单通过 `rg --files src` 核对。

## 5. 各目录收录规则

### 5.1 `exchange/` — 交易所接入层

**收**：`BaseExchange` 接口、CCXT/native venue 适配器、构造适配器的工厂、可选的 `OrderbookCache`，以及所有只服务于“怎么跟交易所说话”的认证、序列化、错误和映射逻辑。

**不收**：任何下单编排（那是 `coordinator/`）、任何策略逻辑（那是 `strategy/`）。

**允许导入 `market/`**——适配器要把 venue 的原始数据构造成领域对象。这是本层唯一的"向上"依赖，且方向固定为 `exchange → market`。

`orderbook_cache.py` 从 `market/` 迁入：它为 CCXT venue 创建 ccxt.pro 实例、只做 WS 行情，是纯粹的 venue I/O。native adapter 可以提供自己的 WS 流，不必依赖该缓存。

`mock.py` 是**测试替身**，生产代码不得导入。它留在 `src/` 内而不是 `tests/`，是因为它实现 `BaseExchange` 的完整接口，必须与该接口同处一地才能在接口变化时立刻失效。

### 5.2 `market/` — 市场抽象层

**收**：`Asset`、`Instrument`、`Quote` 及其注册表、行情获取与缓存。

**不收**：具体 venue 的适配细节（`exchange/`）、策略逻辑（`strategy/`）、测试替身（`exchange/mock.py`）。

**禁止导入 `exchange/`。** 行情获取只对交易所对象做鸭子类型调用（`QuoteFetcher` 只调 `exchange.fetch_*`）。需要类型标注时，在本层用 `Protocol` 描述所需的最小接口，不要引入适配器类型。

`NetworkType` 定义在 `instrument.py`：它描述的是**市场属于哪个网络**，是 `Instrument` 的字段；`exchange/base.py` 从 `market/` 导入它，方向与 `exchange → market` 一致。这一条是解开 `market ↔ exchange` 环的关键。

`pair_matcher.py` 与 `funding_rate_cache.py` 留在 `market/`：前者配对的是 `Instrument`，后者缓存的是市场数据，都是市场概念，只是目前只被 `funding_arb` 消费。

### 5.3 `persistence/` — 持久化层

**收**：建表、迁移、行的读写、`*Row` 数据结构、审计事件。

**不收**：**任何业务层的类型。** 这是本节最重要的一条规则。

持久化层只存不译：它读写列，不构造 `Intent`、`Instrument`、`Quote` 等领域对象。"行 ↔ 领域对象"的转换由拥有该领域类型的层负责。

这条规则一次性解决三个违规边——`persistence` 不再需要 `BLOCKING_STATE`（状态语义归 `coordinator`）、不再需要 `Instrument`/`Asset`（转换归 `market/registry.py`）、不再需要 `NetworkType`（`network` 列按字符串存取）。

```python
# 现在（persistence 认识领域对象）—— 违规
async def load_instruments(self) -> list[Instrument]:
    from src.market.instrument import Instrument
    ...
    return [Instrument(...) for row in cursor]

# 目标（persistence 只返回行）
async def load_instrument_rows(self) -> list[InstrumentRow]:
    return [InstrumentRow(...) for row in cursor]
# 由 market/registry.py 把 InstrumentRow 转成 Instrument
```

### 5.4 `coordinator/` — 执行内核

**收**：`Intent`/`Plan` 及其状态机、五个执行阶段、编排器、计时。

**不收**：策略与信号（`strategy/`）、venue 适配细节（`exchange/`）。`account_type.py` 里的 ccxt 账户类型映射属于适配细节，移入 `exchange/`。

### 5.5 L3 功能模块

`strategy/` 只收量化算法、执行、回测、oneFill 业务；`arbitrage/` 收两类套利的判断和周期。
`price_watch/` 收监控通知与 bot 交互；`trade_log/` 收人工交易记录及管理服务。

策略、信号和买卖过滤规则不下沉到 L1。中立 Bar、K 线取数、时间聚合归 `market/`。
四个功能之间不直接导入，装配层通过公开接口注入协作能力。日志服务只记录人工事实，
不承担真实交易；监控的虚拟信号持仓与量化实际持仓隔离。

量化包内部：框架不导入业务子包；注册表允许惰性载入 algos；algos 可依赖 signals；
backtest、onefill 与实盘运行器依赖框架和下层，不向框架泄漏业务生命周期。

### 5.6 `cli/` — 入口层

**收**：Typer 应用、`build_*` 装配、`agent_api`，以及 `config.py` 的 YAML 读取和分网络凭据选择。
交易所工厂只消费字典，适配器不自行读取凭据文件。

**不收**：任何业务逻辑。命令函数应当只做参数解析 → 调 `bootstrap` 装配 → 调下层 → 渲染输出。

### 5.7 `observability/` — 横向

**收**：指标、结构化日志、追踪。横向层可以被任何层依赖，且**不得依赖任何业务层**。

`src/logging_setup.py` 移入此包，消除 `src/` 根目录下的游离模块。

## 6. 依赖规则

1. 只允许 §3 表中列出的边。新增跨包导入前先确认它在表内；不在表内就先改本文档并说明理由。
2. **同层包之间不得互相导入。** 目前只有 `market → persistence` 一个例外，已在表中显式列出。
3. **禁止环。** 任何 A→B 与 B→A 同时存在都视为错误。
5. 类型检查专用的 `if TYPE_CHECKING:` 导入**同样算依赖**——`market/registry.py` 对 `PersistenceStore` 的引用正是这类。

## 7. 文件与目录命名

- 包名 = 层名，单数：`exchange/`、`market/`、`persistence/`、`coordinator/`、`strategy/`、`cli/`。不使用复数。
- 文件名表达一个主要职责；包名已经表达的层次不重复进文件名（`exchange/base.py`，不是 `exchange/base_exchange.py`）。
- 一个文件原则上不超过 ~500 行。超过时先确认它是否混装了多个职责，而不是直接拆分。文件长度由 `wc -l src/*/*.py` 查询，不在规范里维护行数快照。

## 8. 测试目录对应关系

`tests/` **按模块镜像** `src/`，不按测试类型分目录：

```text
tests/
  test_architecture.py  # 仓库级架构约束
  test_skills.py        # 仓库级 Harness 校验工具与技能发现契约
  exchange/     ← src/exchange/
  market/       ← src/market/
  persistence/  ← src/persistence/
  arbitrage/    ← src/arbitrage/
  coordinator/  ← src/coordinator/
  strategy/     ← src/strategy/
    signals/    ←   src/strategy/signals/
    algos/
    backtest/
  price_watch/  ← src/price_watch/
  trade_log/    ← src/trade_log/
  cli/          ← src/cli/
  e2e/          # 跨模块的端到端测试，无对应源码目录
  fixtures/     # 共享测试数据
```

**测试骨架跟随副作用**：无副作用的阶段（Planner、Validator）用纯单测就够了；有副作用的
（Executor、Reconciler）需要 `MockExchange` + 内存 SQLite。判断一个新组件该配哪种，看它有没有副作用即可。

**测试放哪由被测模块决定，不由测试类型决定。** 当前实际使用的 marker 只有 `network` 和 `slow`
（在 `pyproject.toml` 注册）。不新增 `unit` / `integration` 这类按测试类型分类的目录。

仓库级工具检查放在 `tests/` 根目录。`test_skills.py` 使用临时仓库验证
`scripts/validate_skills.py` 的元数据与发现链接检查，不调用模型，不访问真实交易所。

`tests/e2e/test_dex_testnet.py` 是 Arcus / Hyperliquid 专用真实测试网入口，运行编排位于
同目录的 `dex_testnet_runner.py`。两者 import 不做 I/O，网络用例默认只读；真实发单必须
显式传入 `--dex-testnet-trades`，受每笔和整轮预算约束，证据写入独立运行目录及数据库。
具体参数和验收边界见[DEX 测试网验证](../../user-guide/examples/dex-testnet-validation.md)。

## 9. 检查方式

§3 的依赖表和 §8 的测试目录对应关系由 **`tests/test_architecture.py` 断言**，每次 `pytest`
都会跑，不需要人工核对：

- `test_only_allowed_dependency_edges_exist` — 只允许 §3 登记过的边；新边必须先改本文件
- `test_import_graph_is_acyclic` — 模块级循环导入直接失败；靠惰性导入成立的环要显式登记
- `test_persistence_is_a_leaf` — §5.3 的"只存不译"
- `test_public_symbol_names_are_unique` — 见 [命名规范](naming-conventions.md) §3

类型检查专用的 `if TYPE_CHECKING:` 导入**同样算依赖**（§6 第 5 条），测试会算进去。

要看当前的边而不用等断言失败时：

```bash
uv run --locked pytest tests/test_architecture.py -v
```

新增模块时必须同时更新本文件 §4 的目录树，并确认 §3 的依赖表仍然成立——
如果新模块引入了未登记的边，上面第一个测试会直接失败并指出位置。
