---
name: standalone-runtime-dev
description: Develop or debug OnlineTrader Standalone Trading Runtime, Target Owner, unified order risk & execution planning, 8s short-TTL reconciliation & cross-day rollover, contract identity & startup metadata, optional read-only CTP dual market-feed & settlement history sync, market health/freshness recovery, and maintenance lifecycle.
---

# Standalone Trading Runtime Development

从用户操作对应的柜台事实或工作台命令开始，沿单一 Owner 的调用链定位第一处差异。模块入口见[架构](../../../docs/architecture.md)，业务约束见[运行时合同](../../../docs/runtime.md)。

- 订单与平仓：依次检查 `order_risk.py` 的剩余占量、`execution_planner.py` 的意图优先级、Controller 的发送前 Journal 和 SDK 原生回报。检查迟到回报重绑时复用同一笔子单证据。
- 启动与换日：对照[换日规范](../../../docs/day-rollover.md)核实授权、新日完整快照和旧单是否仍活跃，再检查 `runner_preview.py` 的目标推算。
- 行情门禁：从 `market_permissions.py` 和 `market_health.py` 分别追查交易时段与新开仓报价年龄，逐项核对开、平、撤的影响。
- 存储与维护：按[存储合同](../../../docs/storage.md)区分临时执行库、本机人工来源与历史缓存。切号或更新从 `SAFE_STOP_FOR_MAINTENANCE` 追到进程退出回执。

跨模块设计使用 [occam-review](../occam-review/SKILL.md)，交易改动复核使用 [trading-change-review](../trading-change-review/SKILL.md)。检查范围按 [AGENTS.md](../../../AGENTS.md) 执行。
