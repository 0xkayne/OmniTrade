---
status: current
authority: reference
owner: project maintainers
updated: 2026-12-02
applies_to: src/, tests/, config/ and the four Omnitrade CLI applications
---

# 当前实现状态

Omnitrade 的四个独立程序是 `omnitrade-arb`、`omnitrade-watch`、`omnitrade-journal` 和
`omnitrade-quant`。旧 `onefill` 程序已移除，oneFill 保留为量化入口的子功能。
命令和参数见 [CLI Reference](../../user-guide/cli/index.md)，架构见
[系统架构](../design/sys-architecture.md)。

## 已实现能力

- 套利：`funding` 扫描、自动开平仓、持仓及历史；`spread` 只读检查和受保护的测试网周期。
  两者使用公共 L2，不再有独立价差下单或补齐执行链路；自动对冲限跨所同标的线性永续。
- 监控：价格信号预览、Telegram 通知与订阅；`/log` 注入日志服务，无交易权限。
- 日志：人工记录、查询、导出；不自动复制执行审计为人工交易。
- 量化：`pair_band` 现货做多执行、预演、回测和 oneFill。默认预演，真实运行显式
  `--execute`；主网额外显式选择网络。回测按全局时间推进、下一根开盘模拟成交并反馈组合。
- 执行内核：v2 显式多腿请求、统一执行结果、稳定业务归属、持久化频率控制、共享锁与
  整库阻断、订单确认和恢复；旧 Intent 请求兼容解码。
- 现货库存：成交及基础币费用驱动实际归属和成本，减仓不使用 reduceOnly；可确认的正常
  退出 dust 单独保留，不阻断原任务，也不自动合并到下一轮库存。
- 行情：`src/market/` 提供中性的 K 线、Bar 和时间上下文，缓存包含完整市场身份；
  历史无身份缓存只经显式映射导入，原表保留。
- 账本维护：`scripts/ledger_backup.py` 生成经校验的一致性快照，只创建账本、不替换已有账本，
  备份中的阻断状态原样保留。执行锁和任务锁的进程间互斥、持有者被杀后释放，已在本地文件系统上
  用子进程测试验证；网络文件系统未验证。人工处置流程见
  [人工恢复与账本备份](../../user-guide/configuration/manual-recovery.md)。

四个 L3 模块独立存在于 `arbitrage`、`price_watch`、`trade_log`、`strategy`；目录与允许
依赖边见[目录规范](../standards/directory-structure.md)。真实订单动作统一经过 `coordinator`。
运行配置、连接和关闭由 `src/cli/` 装配；同一账户集合必须使用同一配置和账本。

## 验证入口与边界

```bash
scripts/verify.sh
uv run --locked --extra dev --group docs pytest --collect-only -q
```

默认测试排除 `network`，覆盖未知订单、部分成交与补偿、重启恢复、归属冲突、任务互斥、
费用和 dust、缓存迁移、策略成交反馈及四个 CLI 的装配。离线 Mock 不能证明真实撮合、
网络延迟、签名权限或 NFS 部署环境的锁可靠性。

真实测试网验证需要单独启用。`tests/e2e/test_dex_testnet.py` 默认只读，真实订单须显式
`--dex-testnet-trades`，使用独立数据库和有预算限制的运行报告；见
[DEX 测试网验证](../../user-guide/examples/dex-testnet-validation.md)。

## 当前限制

价差执行只支持测试网的单位乘数线性永续；自动套利不支持反向合约、多标的或同 venue 多腿。量化实盘仅现货
做多。oneFill 仍支持既有反向永续能力，但 Binance 仅普通账户、单向持仓、单资产保证金。
不存在 HTTP/RPC 执行服务，跨应用协调依赖共同账本；不同数据库不会自动合并归属和阻断。
未知历史执行不能靠迁移自动解除阻断，人工处置需要可核对的订单与账户事实。
