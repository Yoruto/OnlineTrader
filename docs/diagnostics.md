# 诊断日志、错误码与故障排查

OnlineTrader 内置 **Runtime & Workbench Diagnostics** 旁路观测系统，用于故障现场还原与契约核对。

---

## 1. 权威边界与核心原则

- **非权威旁路**：诊断记录写入 `<runtime-root>/diagnostics/`，**不是**交易权威、恢复账本或测试通过证明。磁盘满或诊断写入失败绝不传播阻塞交易主循环。
- **每进程单写入器**：Runtime Owner、runtime-view、Workbench 各自最多一个 `Evidence Sink` 异步有界写入小型不可变记录（事件模型 `ONLINE_TRADER_DIAGNOSTIC_EVENT/1`），统一由 `diagnostics/redaction.py` 脱敏（覆盖 `account_key`、`username`/`login`、UNC 路径、Bearer/Deploy/Private/Job 令牌与 URL 凭据）并保留 `runtime_boot_id`、`account_pseudonym`、`configuration_revision` 与 `event_seq`。
- **交易链与历史链分离**：分别使用 `execution_journal_event_seq` 与 `history_snapshot_seq` 关联，不混用模糊的提交 ID。

---

## 2. 盘后切片、退出上报与覆盖语义

- **触发时机**：
  1. 当前 boot 内每 10 秒检查一次：当绑定日历中所有 scope 合约均有 `force_close_at_end` 时，取最晚收盘时间为截止点，当前 UTC 时间不早于截止点即触发一次盘后切片（盘后启动且日历仍为当日时补报一次）；
  2. Runtime 正常退出时由短生命周期独立 `Detached Reporter` 打包并尽力上报（若 `private/diagnostics-upload.json`（`ONLINE_TRADER_DIAGNOSTIC_UPLOAD/2`，可通过 [configure_diagnostics_upload.py](file:///e:/online-trader/scripts/configure_diagnostics_upload.py) 配置）已启用，优先使用项目级 Deploy Token `write_package_registry`）。
- **诚实的覆盖语义**：Reporter 读取活跃文件时截取已观测完整 JSON 行；若存在任何必需活跃流或缺失预期 Workbench 事件，包状态标为 `PARTIAL` 而非完整。Analyzer 结论严格区分 `OBSERVED_OK`、`VIOLATION`、`DEGRADED`、`INCONCLUSIVE`、`NOT_EXERCISED`、`NOT_APPLICABLE`。

---

## 3. 关键排障链路

1. **行情拒绝与停开**：日志须能还原实际失败的报价年龄、交易时段（`market_phase`）、盘口条件及输入依据；区分界面投影过期（`STALE`）与 Owner 行情滞后/断流——Standalone 路径由 Owner 发布 `QUOTE_AGE`（规则 `D01`）、`FEED_HEALTH_BLOCK` 及投影阻断 `MARKET_FEED_<status>`（`FEED_SUSPECTED_STALLED` 等），`DSV_QUOTE_AGE_EXCEEDED` 仅属于 Legacy 路径。
2. **订单全链路与结构性拒单**：事件须能区分 UI 触发、发送前中止、IPC 入队/拒绝、Owner 接收、SDK 调用前、SDK 结果未知（`SEND_POSSIBLE`/`UNKNOWN`）、柜台回报、成交与保护推进；`order_diagnostics.py` 将结构性拒单细分为 `EXCHANGE_OPEN_OR_POSITION_LIMIT`、`SELF_TRADE_PREVENTED`、`INVALID_ORDER_PARAMETERS`、`INSUFFICIENT_FUNDS` 等以便判定是否可重算恢复；反向外部挂单阻塞保护平仓时记录去重阻断 `EXTERNAL_ORDER_PRICE_CONFLICT`（附 `manual_cancel_required` 订单标识）；可选 CTP 辅源异常、溢出或退出码仅记录于旁路状态，绝不传播至 Owner 主循环。
3. **启动失败与 UI 卡顿现场**：
   - 桌面引导启动失败时，`runtime/desktop_bootstrap.py` 将具体 `TraderError` 明细写入 `startup-failure.json`（`message` / `detail`），包括聚合的过期或无效合约列表（`E_STARTUP_METADATA`）；
   - Workbench 卡顿超过阈值（默认 5 秒）时，`UiHangMonitor` 在诊断目录异步写入 `ui-hang-diagnostics.jsonl`（主线程最近 16 帧栈与上下文）及 `ui-hang-faulthandler.log`（全线程堆栈，上限 512 KiB），恢复后记录 `UI_HANG_RECOVERED`；
   - 使用桌面开发启动器时，启动器自身诊断写入 `%LOCALAPPDATA%\OnlineTrader\dev-launcher`，Runtime 诊断仍写入所选 `<runtime-root>/diagnostics/`。
