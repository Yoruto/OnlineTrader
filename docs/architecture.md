# 系统架构与模块边界

## 1. 整体分层

OnlineTrader 采用**执行与展示分离**的单机桌面架构（Standalone Trading Runtime）：

```text
用户 (Windows 交互桌面)
  │
  ├─► Trading Workbench (Qt / PySide6)
  │      ├── desktop/workbench_shell/        ──► 命令编排、Runtime 桥接、维护切号、会话工具、市场读取协调
  │      └── desktop/workbench_ui/           ──► 组件化只读视图、纯视图状态、后台日志/导出 Worker、UI 卡顿监控
  │             ▲                     │
  │             │ (Named Pipe / IPC,  │ CommandBus (同用户 SID, _PipeHandleOwner)
  ├─► runtime-view-process            ▼
  │      └── runtime/view_process.py         ──► 只读视图投影转发（崩溃可重启，无交易权）
  │
  └─► StandaloneDsvOwner (dsv_runtime/standalone_owner.py)  ── 本机唯一 SDK 交易连接与发单控制者
         ├── DsvSession / TargetExecution    ──► 策略评估、账户平仓预算与二元归属收敛、保护状态机、行情健康评估
         ├── OrderRisk / ExecutionPlanner    ──► 统一订单风险派生、按优先级分配撤单/保护/收敛/开仓意图
         ├── ExplicitOrderController         ──► commit-before-send、子单生命周期、8s 短超时防重与迟到重绑
         │      └─► [可选] AlgorithmPort     ──► 懒加载 optional/algo_execution（仅 ORDINARY_OPEN，核心零静态依赖）
         ├── MaintenancePolicy               ──► MONITORING / TRADING / DRAINING 与无平仓维护停机门禁
         ├── 临时执行 Journal (SQLite)        ──► 仅当前 boot 存活，退出即删除
         ├── ManualOrderOrigins (SQLite)     ──► %LOCALAPPDATA% 本机人工委托来源库（MachineGuid 摘要，保留 31 天）
         ├── DsvSdkAdapter                   ──► 绑定 TqSdk，统一账户持仓快照与委托/成交/行情事实接入
         │      └─► [可选] MarketFeedMgr     ◄── 只读 CTP MdApi 子进程 (--ctp-md-worker, 旁路对照与有界录制)
         └── BrokerHistoryWriter             ──► 串行写入可重建 account-history.db (WAL 一致性读取)
                ▲
                └── AccountHistorySyncWorker ◄── [SimNow] 短生命周期只读结算单子进程 (--ctp-settlement-worker)
```

---

## 2. 四条执行路径

| 路径 | 入口与 Owner | 适用合同 |
| --- | --- | --- |
| **Standalone Trading Runtime（默认）** | `online-trader-desktop --runtime-root`、便携版 `OnlineTrader.exe`、`runtime run` | 本机单 Runtime + 临时执行库 + 期货账户权威 + 非阻塞交易与二元归属收敛；默认 `DISARMED` 启动。 |
| **Legacy（仅显式维护）** | `simulation run`、`dsv run`、`simnow run` 及旧工作台启动链 | 保留原 Kernel Owner 与历史恢复合同，禁止作为默认启动或打包路径。 |
| **Replacement candidate** | `dsv replacement-run`、`simnow replacement-run` | `DsvSession` + `ExplicitOrderController` + `Journal` + `DsvSdkAdapter` 严格核对对照路径，不与 Legacy 共用发送者。 |
| **Isolated QA** | `offline-dsv`、`qa/dsv_parity/`、`qa/test_runner.py` | 离线/本地受控回放与 `FakeBroker` 仿真，严禁接入真实账户或作为在线输入端口。 |

---

## 3. 模块边界导航

| 模块领域 | 核心源码入口 | 负责职责 (`owns`) | 禁止越权 (`must_not_own`) |
| --- | --- | --- | --- |
| **桌面壳层与引导** | [entrypoint.py](../src/online_trader/desktop/entrypoint.py)、[runtime_bootstrap.py](../src/online_trader/desktop/runtime_bootstrap.py)、[workbench.py](../src/online_trader/desktop/workbench.py)、[workbench_layout.py](../src/online_trader/desktop/workbench_layout.py)、[workbench_instance.py](../src/online_trader/desktop/workbench_instance.py)、`src/online_trader/desktop/workbench_shell/`（`host.py`、`commands.py`、`maintenance.py`、`runtime_bridge.py`、`session_tools.py`、`market_reads_coordinator.py`）、`src/online_trader/desktop/runtime_client/` | 窗口装配、`WorkbenchHost`/`MarketLayoutHost` 显式 Protocol 契约、IPC 附着与断连恢复、`CommandBus` 命令提交与 OCC `target_revision` 绑定、账户冷切换与维护停机协调、有界市场读取协调 | SDK 下单、柜台持仓/成交裁决、写执行账本、跨 boot 命令责任 |
| **桌面组件与报表/监控** | `src/online_trader/desktop/workbench_ui/`（含 `view_state.py`、`log_worker.py`、`export_worker.py` 及各功能面板）、[trade_parameters_panel.py](../src/online_trader/desktop/trade_parameters_panel.py)、[symbol_editor.py](../src/online_trader/desktop/symbol_editor.py)、[algo_execution_panel.py](../src/online_trader/desktop/algo_execution_panel.py)、[market_feed_panel.py](../src/online_trader/desktop/market_feed_panel.py)、[reports.py](../src/online_trader/desktop/reports.py)、[ui_hang_monitor.py](../src/online_trader/desktop/ui_hang_monitor.py) | 组件化只读投影展示、纯视图状态计算、后台日志解析与报表导出 Worker、参数草稿与预览、UI 卡顿监控；`scripts/static_gate.py` 的 `WORKBENCH_SHELL_MODULES` 禁止 `workbench_ui/*` 反向导入壳层与客户端模块 | 反向导入 `workbench`/`workbench_layout`/`workbench_shell`/`runtime_client`/`runtime_bootstrap`、直接发单或写执行库 |
| **Runtime 引导、进程身份与传输** | [standalone.py](../src/online_trader/runtime/standalone.py)、[launch.py](../src/online_trader/runtime/launch.py)、[desktop_bootstrap.py](../src/online_trader/runtime/desktop_bootstrap.py)、[instance.py](../src/online_trader/runtime/instance.py)、[instance_registry.py](../src/online_trader/runtime/instance_registry.py)、[process_identity.py](../src/online_trader/runtime/process_identity.py)、[maintenance_policy.py](../src/online_trader/runtime/maintenance_policy.py)、[shutdown.py](../src/online_trader/runtime/shutdown.py)、[startup_metadata.py](../src/online_trader/runtime/startup_metadata.py)、[owner_tick.py](../src/online_trader/runtime/owner_tick.py)、[named_pipe.py](../src/online_trader/transport/named_pipe.py) | 单机防双开锁（`RuntimeLock`）、`runtime-instance.json` 注册与 Win32 进程创建时间/退出等待、单句柄所有者 `_PipeHandleOwner`、`MONITORING`/`TRADING`/`DRAINING` 派生与无平仓维护停机、启动合约元数据校验、Owner Tick 异常分级 | 除 Target Owner 外的第二个发单控制者、跨设备账号互斥锁、旧账本交接 |
| **Standalone Target Owner** | [standalone_owner.py](../src/online_trader/dsv_runtime/standalone_owner.py)、[owner_binding.py](../src/online_trader/dsv_runtime/owner_binding.py)、[standalone_commands.py](../src/online_trader/dsv_runtime/standalone_commands.py)、[standalone_projection.py](../src/online_trader/dsv_runtime/standalone_projection.py)、[server.py](../src/online_trader/kernel/server.py) | 当前 boot 唯一目标执行与 SDK 发送控制、有界控制面调度（`25ms` 入站预算 + `15ms` 异步热增任务预算）、IPC 命令裁决与投影适配、`SAFE_STOP_FOR_MAINTENANCE` 与安全平仓停机证据 | 用户可选的第二套执行核心、与 Legacy Kernel 并行发单 |
| **DSV 策略与订单执行内核** | `src/online_trader/dsv_core/`、`src/online_trader/dsv_runtime/`（[types.py](../src/online_trader/dsv_runtime/types.py)、[runner.py](../src/online_trader/dsv_runtime/runner.py) + `runner_{commands,preview,protection}.py`、[controller.py](../src/online_trader/dsv_runtime/controller.py) + `controller_{convergence,reconciliation,algo}.py`、[sdk_adapter.py](../src/online_trader/dsv_runtime/sdk_adapter.py) + `sdk_{native_facts,subscriptions,calendar_refresh,market_snapshot,startup,reconciliation}.py`、[order_risk.py](../src/online_trader/dsv_runtime/order_risk.py)、[target_execution.py](../src/online_trader/dsv_runtime/target_execution.py)、[execution_planner.py](../src/online_trader/dsv_runtime/execution_planner.py)、[manual_inventory.py](../src/online_trader/dsv_runtime/manual_inventory.py)、[market_health.py](../src/online_trader/dsv_runtime/market_health.py)、[market_permissions.py](../src/online_trader/dsv_runtime/market_permissions.py)、[startup_inference.py](../src/online_trader/dsv_runtime/startup_inference.py)）、[journal.py](../src/online_trader/dsv_storage/journal.py)、[manual_origins.py](../src/online_trader/dsv_storage/manual_origins.py) | 策略信号、订单风险视图、二元归属分类（本机人工 vs 非人工）、账户级平仓预算与轮内分配、行情权限与健康评估、发送前持久化、`dsv_core` 纯逻辑计算 | `dsv_core` 严禁依赖 SDK、Qt、I/O、系统时钟及 Legacy Owner |
| **可选算法执行（Opt-in）** | [algorithm_port.py](../src/online_trader/execution/algorithm_port.py)、[algorithm_loader.py](../src/online_trader/execution/algorithm_loader.py)、[algorithm_metrics.py](../src/online_trader/execution/algorithm_metrics.py)、[controller_algo.py](../src/online_trader/dsv_runtime/controller_algo.py)、`optional/algo_execution/` | 懒加载可选算法包、普通开仓（`ORDINARY_OPEN`）Adaptive 定价与 `DIRECT`/`TWAP` 分批建议、核心终审门禁与滑点/成交率指标 | 核心静态导入算法包、越过 `ExplicitOrderController` 发单、接管平仓/止损/保护/强平或独立持仓账本 |
| **只读视图、历史同步与报表导出** | [view_process.py](../src/online_trader/runtime/view_process.py)、[account_cache.py](../src/online_trader/runtime/account_cache.py)、[history_sync.py](../src/online_trader/runtime/history_sync.py)、[export.py](../src/online_trader/runtime/export.py) | `runtime-view` 投影转发、单一写者 `BrokerHistoryWriter` + 单并发 `AccountHistorySyncWorker` 写入 `account-history.db`、统一 WAL 一致性只读查询与 CSV/XLSX/JSON 导出 | 订单发送、持仓权威裁决、写回执行账本 |
| **只读 CTP 子进程（限定例外）** | 行情辅源：[market_data.py](../src/online_trader/gateway/market_data.py)、[ctp_market.py](../src/online_trader/gateway/ctp_market.py)、[ctp_worker.py](../src/online_trader/gateway/ctp_worker.py)、[market_feed_recorder.py](../src/online_trader/gateway/market_feed_recorder.py)、[market_feed.py](../src/online_trader/dsv_runtime/market_feed.py)；历史结算：[ctp_settlement.py](../src/online_trader/gateway/ctp_settlement.py) | 两类隔离的只读子进程：（a）`--ctp-md-worker`（仅 `MdApi`，P1/P2 行情对照与有界录制）；（b）`--ctp-settlement-worker`（SimNow 短生命周期只读 `TraderApi`，仅 `ReqAuthenticate`/`ReqUserLogin`/`ReqQrySettlementInfo` 查询近 5 日结算单）。两类子进程崩溃/超时均不影响主交易链 | 下单/撤单、访问控制管道或临时 Journal、修改账户交易事实或绕过主行情/交易门禁；`--ctp-md-worker` 严禁创建 `TraderApi` |
| **凭据、受管更新与发行** | [accounts.py](../src/online_trader/accounts.py)、[portable_config.py](../src/online_trader/runtime/portable_config.py)、[updates.py](../src/online_trader/updates.py)、[update_install.py](../src/online_trader/update_install.py)、[update_ui.py](../src/online_trader/desktop/update_ui.py)、[build_identity.py](../src/online_trader/build_identity.py) | 统一 `CredentialProvider`（`WindowsVault` / `PlaintextCredentialProvider`）、GitLab/极狐版本发现与校验下载、非独立更新载荷校验、`versions/` 原子切换与回滚、构建身份追溯 | 交易权与下单控制、修改或迁移根目录 `runtime/` 配置与账本 |
| **离线 QA 与场景引擎** | `qa/dsv_parity/`、`qa/scenario_engine/`、`qa/market_data/`、[test_runner.py](../qa/test_runner.py)、[diff_harness.py](../qa/diff_harness.py)、[perf_baseline.py](../qa/perf_baseline.py)、[view_perf_baseline.py](../qa/view_perf_baseline.py)、[fake_broker.py](../qa/target_owner/fake_broker.py)、[offline_endpoint.py](../src/online_trader/dsv_runtime/offline_endpoint.py) | 冻结 fixture 与录盘行情（`MARKET_REPLAY_FIXTURE/1`）回放、QA 专用 Owner 子进程、差分基线与性能基线采集、故障注入与虚拟时钟仿真 | 接入生产在线 SDK 模式、替代实盘/实包验收 |
