---
status: current
authority: normative
owner: project maintainers
updated: 2026-12-02
applies_to: all files under docs/ and all AI-assisted project changes
---

# Docs 编写规范

本文档是 Omnitrade 文档系统的唯一编写规范。所有新增、修改和删除文档的工作都必须遵循本文档；当其他文档与本文档冲突时，以本文档为准。

**本文档的产物是整个 `docs/` 系统，因此它自己也受 §10 的伴生核对约束**——`harness/omnitrade-docs-audit/` 把下面各节中可判定的断言逐条转成可执行检查。规范写得再对，也是写代码时才会被想起的那一类知识；伴生件的存在就是为了让「想起」不必依赖记性。

## 1. 文档系统目标

文档的首要读者是项目开发者和参与开发的 AI。文档必须让读者能够回答三件事：

1. 当前项目有哪些已经实现的能力。
2. 当前能力使用哪些唯一的概念、类型、状态和路径表达。
3. 修改代码时哪些约束不能被破坏。

文档不是聊天记录、开发日志或愿望清单。不能把推测、过期实现、临时任务拆分和未验证的代码示例写成当前规范。

**每一条「当前 / 默认 / 支持 / 保证」都是对项目的一次断言。** 这类断言失效时不会报错：读者会照着它去做，做错之后也不会回头怀疑文档。所以本规范反复强调两件事——断言必须能定位到源码、配置或测试；以及断言失效必须有通道被发现（§10）。

## 2. 目录结构

`docs/` 只保留两个业务文档目录：`user-guide/` 面向使用者，`developer-guide/` 面向开发者和 AI。两者内部都按文档用途划分为固定子目录，不允许出现其他子目录：

```text
docs/
  docs-paradigm.md       # 本文档，唯一的文档编写规范
  index.md               # 文档入口
  assets/                # 静态资源（位图等），不作为文档分类
  user-guide/            # 用户运行项目必须知道的内容
    index.md             # user-guide 的索引
    getting_started/     # 安装、配置与第一次运行
    cli/                 # 命令行使用方式
    configuration/       # 配置项与预交易限制
    examples/            # 功能使用示例
    api/                 # 可供外部使用的接口
  developer-guide/       # 开发、扩展、设计和查阅的全部内容
    index.md             # developer-guide 的索引和阅读路径
    design/              # 功能模块与架构的设计文档；文件名 <域>-<主题>.md
    standards/           # 开发规范定义文档
    reference/           # 参考文档
      api/               # 从源码 docstring 生成的公开 Python API
    harness/             # AI 开发流程：范本 + skills/ + 伴生核对 skill
```

### `user-guide/`

只描述当前用户可以使用的能力：安装、配置、命令、运行方式、输出、风险和故障处理。用户指南中的命令和配置示例必须与当前源码一致，并且优先使用可以直接复制执行的示例。

| 子目录 | 收录内容 |
|---|---|
| `getting_started/` | 安装步骤、凭据与风险配置、第一次 `--dry-run`（至少包含 `quickstart.md`） |
| `cli/` | 命令行入口、参数、输出和退出码 |
| `configuration/` | 配置文件说明和预交易限制、人工恢复流程 |
| `examples/` | 按功能分组的可运行示例 |
| `api/` | 可供外部调用的接口；只能写已在源码和测试中确认的接口，未实现的 HTTP / RPC 服务必须标注为 proposal 或直接不写 |

### `developer-guide/`

`developer-guide/` 按文档**用途**划分子目录，而不是按技术名词或历史任务划分。新增文档必须先判断它属于哪一类；除 `index.md` 外，不允许在 `developer-guide/` 根目录直接新增页面。

| 子目录 | 收录内容 | 判定标准 |
|---|---|---|
| `design/` | 系统架构、产品与领域约束、状态机、不变量、各层设计、交易所接入设计、策略设计、Agent 接口设计 | 回答「系统为什么这样设计、各模块如何协作」 |
| `standards/` | 代码结构、命名、测试规范及其他开发约定 | 回答「写代码时必须遵守什么」 |
| `reference/` | 源码 docstring 生成的 API、当前实现状态、外部 venue API 等查阅型资料 | 回答「查什么」，不描述做法 |
| `harness/` | 项目开发使用的 skill、MCP、plugin 及 AI 开发入口约定 | 服务于 AI 开发流程本身，不描述产品行为 |

设计文档和 API 文档不能再作为 `docs/` 顶层分类存在，只能出现在 `developer-guide/design/` 和 `developer-guide/reference/` 下。

#### `design/` 的文件命名

`design/` 保持平铺，不建子目录；**层级由文件名前缀表达**。每份设计文档必须命名为
`<域>-<主题>.md`，域前缀是封闭集合，与 `src/` 的依赖方向一致：

| 域 | 含义 | 对应源码 |
|---|---|---|
| `sys-` | 全系统，跨层 | 无单一包 |
| `base-` | 公共执行内核与基础层 | `src/exchange/`、`src/market/`、`src/coordinator/`、`src/persistence/` |
| `strat-` | 策略层（消费执行内核） | `src/strategy/` |
| `entry-` | 外部入口与边界 | `src/cli/` |

新增文档必须落入已有域；确实需要新域时，**先在本规范登记再创建文件**。

### 根目录文件

根目录只放 `docs-paradigm.md` 和 `index.md`。

**架构图是生成物，不是手绘图片。** 图以 graphviz `.dot` 源码入库，渲染为 `.svg` 存入
`docs/assets/`，由文档正文相对引用：

```
docs/assets/
  <模块名>.dot     # 源码：手写、可 diff、入库
  <模块名>.svg     # 生成物：由 dot 渲染，入库但**禁止手工编辑**
```

三条硬约束：

1. **`.dot` 与 `.svg` 必须同时提交**，不得只交其中一个。只交 `.svg` 就退回了「没有生成
   脚本的静态图片」——那正是本项目删掉上一批架构图的原因（见 `git log 3eae116`）。
2. **重新生成入口是 `scripts/render_diagrams.sh`**，`--check` 模式比对 `.svg` 是否与 `.dot`
   一致，已接进 `./scripts/verify.sh` 的 `diagrams` 阶段。这是
   `harness/meta-skills/README.md`「共享的验证共识」要求的落地：能自动生成的产物必须有
   一个可执行的重新生成入口，否则若干次变更后会静默失真。渲染使用 `scripts/diagram-fonts.conf`
   固定字体为 Liberation Sans（Debian/Ubuntu 的 `fonts-liberation` 包）：文字宽度决定节点宽度，
   不固定字体时同一份 `.dot` 在不同机器上会渲染出不同的 `.svg`，`--check` 就会在 CI 上失败。
3. **禁止手工编辑 `.svg`**，改动一律改 `.dot` 后重新生成。手工改过的 `.svg` 会在下一次
   重新生成时被覆盖，而覆盖前它看起来是对的。

图的画法（分层、语义标注、节点对应真实符号）见
`harness/meta-skills/1-architecture-analysis/architecture-analysis.md` §4。

`docs/assets/` 不作为文档分类，只放静态资源。功能说明、需求说明、状态说明和理论说明必须
归入 `developer-guide/`；用户操作说明必须归入 `user-guide/`。

## 3. 权威级别

项目采用以下权威顺序：

1. 当前源码、配置文件和测试：已实现行为的最终依据。
2. `authority: normative` 的开发者文档：对概念、流程、状态和约束的正式说明。
3. `authority: reference` 的用户/API 文档：对当前使用方式或公开接口的准确索引。
4. `authority: proposal` 的设计文档：尚未实现或尚未批准的方案，不能指导当前代码修改。

当源码和文档不一致时，先修正文档或明确记录代码缺陷；不能在文档中保留两个都像正确答案的说法。

## 4. 正式文档元数据

每份正式文档必须在文件开头声明以下元数据：

```yaml
status: current       # current | proposal | deprecated
authority: normative  # normative | reference | proposal
owner: project maintainers
updated: YYYY-MM-DD
applies_to: "具体模块、命令或版本范围"
```

字段约束：

- `current` 只能描述当前代码已经支持的内容。
- `proposal` 必须同时说明未实现的部分和批准条件。
- `deprecated` 只用于仍需短期迁移的内容；不再适用的旧文档直接删除，不建立 archive 目录保存过期规范。
- `updated` 在文档内容发生变化时必须更新。
- `applies_to` 必须写出模块、命令、配置或版本范围，不能使用“全部系统”这类无法验证的描述。

**`applies_to` 是机器可用的字段，不只是给人看的。** 它写出的源码路径让「这次改动推翻了哪些文档的断言」可以被反查（`grep -l 'src/persistence' docs/developer-guide/design/*.md`），这是 §10 的核对能够收敛的前提。写成一个模糊的范围，核对就退化成把全部文档重读一遍。

**`SKILL.md` 不适用本节。** 本项目对 skill 的 frontmatter 使用封闭字段集合（`name` / `description` / `license` / `allowed-tools` / `metadata` / `compatibility`），额外字段由 `scripts/validate_skills.py` 拒绝；客户端实际加载另行验收。上面这五个文档字段要写就挂在 `metadata:` 键下——`harness/skills/` 与 `harness/<核对 skill>/` 下的每个 `SKILL.md` 都采用这种写法。

## 5. 文档生命周期

功能发生变化时，文档维护遵循以下流程：

1. 先检查现有文档是否仍准确覆盖新实现。
2. 能够保持原文档语义时，直接修改原文档并更新 `updated`。
3. 原文档的核心前提已经失效时，删除旧文档，重新创建一份完整的新文档；不要在旧文档末尾不断叠加“新版本说明”。
4. 删除或重命名文档后，必须同步更新 `index.md`、MkDocs 导航、交叉链接和 AI 入口文件。
5. 完成代码功能时，代码、测试和当前文档必须在同一次变更中保持一致。

禁止把以下内容作为当前文档保留：阶段性 subagent 契约、已完成的重构计划、过时的状态快照、与当前代码路径不一致的接入指南、无法运行的配置示例。

**第 4 条最容易漏，且漏了有机械信号。** 重命名一个页面要同步四类位置：`mkdocs.yml` 的 nav、`developer-guide/index.md` 的表格、所有指向它的相对链接、根目录 `AGENTS.md` 和 `CLAUDE.md` 各自的入口指针。前两类漏了会变成 orphan page 或死链，由 §9 的 `mkdocs build --strict` 当场抓住；纯文本路径不被 MkDocs 校验，仍要逐项核对（§10）。

## 6. 术语和标识符规则

- 一个概念只定义一个正式名称。别名只能在第一次出现时注明，之后全部使用正式名称。
- 状态、枚举值、命令、配置键、模块路径和类名必须使用源码中的精确拼写。
- 不得为了让文字“更好懂”而创建源码中不存在的新状态或新层级。
- 文档中使用的缩写必须在第一次出现时展开；跨文档使用的术语应先写入术语章节，再在其他文档复用。
- 任何“当前”“默认”“支持”“保证”等断言都必须能在源码、配置或测试中找到依据。

正式术语表与禁用同义词、模块词根表、保留后缀表由 [命名规范](developer-guide/standards/naming-conventions.md) 维护，本规范不复制它们的内容——复制出来的第二份会在下次改名时腐烂，而且没有任何检查会发现。

## 7. 各类文档的写法

### 用户文档（`user-guide/`）

按“目的 → 前置条件 → 命令/配置 → 预期结果 → 失败处理”组织。每个命令至少包含用途、必填参数、一个可运行示例和退出/错误行为。不要把内部类名、历史阶段名或未公开接口写入用户指南。

### 开发规范（`standards/`）

按“范围 → 组件职责 → 数据流/状态 → 不变量 → 源码位置 → 测试位置”组织。架构文档只描述当前实现；无法从代码确认的内容必须单独标记为 proposal。

### API Reference（`reference/api/`）

API Reference 以源码 docstring 自动生成内容为准。手写部分只负责模块索引、公开入口和调用约束，不复制另一套函数签名或参数默认值。

### 设计文档（`design/`）

文件名必须是 `<域>-<主题>.md`，域前缀取自本文 §2 的封闭集合，**不得使用集合之外的域**。

正文必须说明问题、决策、替代方案、影响范围和实现状态。已批准但尚未实现的设计使用
`status: proposal`；实现完成后应合并进 `standards/` 或 `reference/`，并删除重复的设计正文。
一个功能域的完整设计文档应同时覆盖**模型/为什么**与**实现/怎么做**两层——
只写理论而不描述对应源码的文档会与实现脱节，不算合格的设计文档。

**设计与架构分析的产物是「图 + workflow 文档」成对**，不是只有文字。图给出结构与接口，
文档给出因果与流程；只有图，读者会猜两个模块为什么相连，只有文字，读者会在长文档里迷路。
图的画法与 workflow 文档的固定骨架见
`harness/meta-skills/1-architecture-analysis/architecture-analysis.md`（架构分析范式） §4、§5——
那份文档是项目的架构分析范式，`design/` 下每个模块都按它产出。

### LLM Harness（`harness/`）

记录 AI 开发流程本身：有哪些 skill、各自在什么时机加载、验证门禁是什么。它描述的是**流程**
而不是产品行为，因此不放架构说明或功能设计。

写这类文档时只写**规则**，不抄**快照**：不要在这里复制设计文档清单、依赖边表或命名后缀表，
而是指向 `standards/` 的对应章节和 `design/` 的具体页面。复制出来的第二份会在下次架构调整时
腐烂，而且没有任何检查会发现。

`harness/` 下有三类内容，判定标准是「它是本项目的东西，还是范本」：

| 位置 | 是什么 | 会不会随项目更新 |
|---|---|---|
| `harness/meta-skills/` | **范本**：项目启动时一次性用来建立这套体系的方法 | **不更新**，冻结在建成那一刻 |
| `harness/skills/` | **产物**：本项目的开发流程 skill 正文 | 随流程变化更新 |
| `harness/<name>/` | **产物**：各范式的伴生核对 / 自进化 skill（§10） | 随被核对对象变化更新 |

`meta-skills/` 是范本而不是项目文档，所以它不参与 MkDocs 站点构建（`mkdocs.yml` 的 `exclude_docs`）——
它 `examples/` 下的页面引用的是范本自己那个项目的路径，在本仓库里必然是死链。
新增 skill 时必须同步更新 `harness/index.md` 的索引表和 MkDocs 导航。

**skill 正文只保留在 `docs/` 内。** Codex 通过 `.agents/skills/<name>`、Claude Code 通过
`.claude/skills/<name>` 发现项目 skill；两处都使用相对符号链接直接指向同一份正文目录。
目录名、`SKILL.md` 的 `name` 和发现链接名称必须一致。这样两个工具和 MkDocs 使用同一份
技能内容，文档树也不依赖指向外部的链接。

根目录 `AGENTS.md` 与 `CLAUDE.md` 是各工具独立的项目入口，分别包含适用工具的操作指引，
直接关联已有设计、规范和 Harness 文档；两者不互相引用、加载或链接。同步或核对文档时，
仍要分别维护两个入口中的路径，不把其中一个当作另一个的规则来源。

## 8. AI 开发约束

这套约束已落成三个按开发阶段加载的 skill（`omnitrade-plan`、`omnitrade-implement`、
`omnitrade-docs-sync`，见 [Harness](developer-guide/harness/index.md)），
它们在「设计改动」「写代码」「改完代码」三个时刻分别把下面的要求带进上下文。

AI 开始编码前必须：

1. 阅读本文档和对应的 `user-guide/` 或 `developer-guide/` 页面。
2. 使用 `rg` 检查已有术语、状态、配置键和模块路径。
3. 先复用现有概念；确需新概念时，在开发者规范中先定义，再修改代码。
4. 不得因为问题暂时没有文档就自行创建新的同义词、状态或抽象层。
5. 代码完成后同步更新受影响的当前文档，并删除已经不适用的旧文档。

**这套约束的局限要说清楚：自然语言任务是否触发 skill 由模型判断，不能保证每次选中。**
`scripts/validate_skills.py` 检查技能定义和两套发现链接的静态一致性，不证明运行时加载或自然触发。
机器还能检查另一部分——
跨层依赖边、循环导入、`persistence/` 的叶子性、公开符号唯一性、凭据不外泄，这些由
`tests/test_architecture.py` 断言；死链与孤儿页由 `mkdocs build --strict` 断言。
`harness/index.md` §5 把这两类分开列了，改动时值得看一眼自己依赖的是哪一类。

## 9. 提交前检查

文档变更完成后至少执行：

```bash
uv run --locked --group docs mkdocs build --strict --site-dir /share/$USER/tmp/omnitrade-mkdocs-site
uv run --locked pytest -m "not network"
```

提交前运行 `scripts/verify.sh` 覆盖完整门禁；它同时设置当前用户的共享缓存与生成物路径。
源码、环境、缓存及运行账本的存储约定见 `scripts/README.md`。涉及 Harness 正文或发现链接时，
可单独运行 `./scripts/verify.sh skills` 检查元数据和两套发现入口。

同时检查：

- MkDocs 导航没有 orphan page 或死链接。
- 示例中的命令、配置键和源码路径存在。
- 每份正式文档的元数据完整且日期正确。
- 没有遗留旧名称、旧路径或相互冲突的数字统计。
- 文档变更没有把 secrets、真实凭据或生成产物写入仓库。

§10 的伴生 skill 把这份清单组织成可执行流程，以「功能开发完成后」作为约定的调用时机。
完成任务时仍须确认已经运行相应核对；自然匹配遗漏时显式调用。

## 10. 伴生核对 skill

本文档的产物是**文档系统**，它本身不能执行，因此按
`harness/meta-skills/7-skill-rsi/skill_self_optimization.md`（skill 自我优化与产物核对）
生成的是**核对型**伴生 skill，而不是自进化型。

**为什么必须有。** §9 只在**文档变更时**检查文档，而文档失效的原因通常不在文档侧——
**代码变了，文档没变**。这类失效不产生任何信号：死链会被 `mkdocs --strict` 抓住，但一句
仍然格式正确、只是不再成立的断言不会。读者照着它做错之后，也不会回头怀疑文档。

**它做什么。** 每次功能开发完成后跑一次核对，把本节下表的每一行转成一条可执行检查，
产出偏差条目：

| 核对对象 | 判定依据 |
|---|---|
| 文档树 | §2 的目录结构：有无未收录的子目录、有无 orphan page |
| 元数据 | §4 的五个字段是否完整，`updated` 是否随内容变化 |
| 文档中的断言 | §6 要求的依据：命令可执行、配置键与源码路径存在、符号可定位 |
| 文档的时限性 | `status: current` 的文档是否描述了代码尚不支持的内容 |
| §5 的禁令 | 是否残留旧名称、旧路径、相互冲突的数字统计 |
| §9 的检查项 | 全部转成可执行的核对项，逐条给出通过与否 |
| 交叉链接 | 被改名/删除的页面：nav、索引表、相对链接、`AGENTS.md` 与 `CLAUDE.md` 的独立入口指针是否同步 |

**三条约束。**

- 每条断言必须指向一个可读取的源码位置、一条可执行的命令或一个可解析的路径。定位不到的断言
  **单列**，**不上报为偏差**——无法核对和与实现不符是两件事，混在一起会让偏差清单被噪音淹没。
- 核对在**功能开发完成后**触发，不看开发规模：只改了一行也可能让一段文档失效。
- 偏差只产出**条目草案**，改文档由人判定后执行；不得在核对时就地改文档——就地修改会让漂移本身
  失去记录价值。

**存放。** 伴生 skill 独立存放于 `harness/omnitrade-docs-audit/`；本规范是规范正文，留在 `docs/`
根目录，不搬进 `harness/`——`harness/` 收录的是服务于 AI 开发流程的 skill，不是产品文档。

**其余范式的伴生件。** 同样是「断言」类产物的还有 `standards/` 下的两份规范与 `design/` 的架构分析，
它们各自也有核对型伴生 skill；「流程」类产物（三个开发阶段 skill）配的是自进化型。
全部伴生件的清单与分工见 [Harness](developer-guide/harness/index.md) §3。
