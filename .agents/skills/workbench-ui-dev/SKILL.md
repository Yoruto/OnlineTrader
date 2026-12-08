---
name: workbench-ui-dev
description: Develop, refactor, or review the OnlineTrader PySide6 Trading Workbench UI (desktop/workbench.py, workbench_layout.py, desktop/workbench_shell/*, desktop/workbench_ui/*, TradeParametersPanel, SymbolEditorDialog, MarketFeedMonitorPanel, AlgoExecutionPanel, StandaloneReportsWindow, UiHangMonitor).
---

# PySide6 Trading Workbench UI Development

从用户操作的面板、命令或投影入手。窗口入口与用户可见行为见[工作台合同](../../../docs/workbench.md)，模块归属见[架构](../../../docs/architecture.md)。

- 修改面板时沿 `workbench_ui/` 的信号或回调追到 `workbench_shell/`。前者负责控件和显示状态，后者负责编排、IPC 与工作台生命周期。
- 命令异常从 CommandBus 的 `command_id`、账号与 `target_revision` 追到 Owner 回执。检查重连或切号时旧回执是否仍能更新新界面。
- 卡顿或布局抖动先定位当前页的同步查询、高频列宽调整及后台结果投递。日志、历史和导出由 Worker 处理；切号或关闭后检查旧结果、定时器和线程的归属。
- 参数编辑从草稿、预览到生效逐步核对。遇到可处置错误，沿用户可执行的界面动作走读恢复路径；运行时可安全恢复的内部状态由 Owner 处理。

涉及交易权限时核对[运行时合同](../../../docs/runtime.md)，现场卡顿取证见 [live-trading-diagnostics](../live-trading-diagnostics/SKILL.md)。检查范围按 [AGENTS.md](../../../AGENTS.md) 执行。
