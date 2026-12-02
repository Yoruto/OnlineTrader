# 系统架构与模块边界

## 1. 整体分层

OnlineTrader 采用**执行与展示分离**的单机桌面架构（Standalone Trading Runtime）：

```text
用户 (Windows 桌面)
  │
  ├─► Trading Workbench (Qt / PySide6)       ──► desktop/workbench_ui/ 组件化只读投影 + CommandBus 命令提交 + 只读报表导出
  │        ▲                        │
  │        │ (Named Pipe / IPC)     ▼
  ├─► runtime-view-process                   ──► 只读视图投影服务（不持有交易权）
  │
  └─► Standalone Runtime Owner               ──► 唯一 SDK 连接与下单控制者（单线程主循环）
           ├── DsvSession / TargetExecution  ──► 策略评估、账户平仓预算与目标收敛、保护状态机、行情健康评估
           ├── OrderRisk / ExecutionPlanner  ──► 统一订单风险派生、按优先级分配撤单/保护/收敛/开仓意图
           ├── ExplicitOrderController       ──► commit-before-send、子单生命周期、UNKNOWN 占量、单活线程核对探测
           │      └─► [可选] AlgorithmPort   ──► 懒加载 optional/algo_execution（仅普通开仓建议，核心零静态依赖）
           ├── MaintenancePolicy             ──► MONITORING / TRADING / DRAINING 与无平仓维护停机门禁
           ├── 临时执行 Journal (SQLite)      ──► 仅当前 boot 存活，退出即删除
           ├── DsvSdkAdapter                 ──► 绑定 TqSdk，行情/持仓/委托事实接入
           │      └─► [可选] MarketFeedMgr   ──► 旁路消费独立只读 CTP MdApi 子进程（P1/P2 对照与有界录制，不影响主链）
           └── BrokerHistoryWriter           ──► 写入可重建的 account-history.db 缓存（WAL 一致性读取）
```

---

## 2. 四条执行路径

| 路径 | 入口与 Owner | 适用合同 |
| --- | --- | --- |
| **Standalone Trading Runtime（默认）** | `online-trader-desktop --runtime-root`、便携版 `OnlineTrader.exe`、`runtime run` | 本机单 Runtime + 临时执行库 + 期货账户权威 + 全账户收敛；默认 `DISARMED` 启动。 |
| **Legacy（仅显式维护）** | `simulation run`、`dsv run`、`simnow run` 及旧工作台启动链 | 保留原 Kernel Owner 与历史恢复合同，禁止作为默认启动或打包路径。 |
| **Replacement candidate** | `dsv replacement-run`、`simnow replacement-run` | `DsvSession` + `ExplicitOrderController` + `Journal` + `DsvSdkAdapter`，不与 Legacy 共用发送者。 |
| **Isolated QA** | `offline-dsv`、`qa/dsv_parity/`、`qa/test_runner.py` | 离线/本地受控回放与 `FakeBroker` 仿真，严禁接入真实账户或作为在线输入端口。 |

---

## 3. 模块边界导航

| 模块领域 | 核心源码入口 | 负责职责 (`owns`) | 禁止越权 (`must_not_own`) |
| --- | --- | --- | --- |
| **桌面客户端与引导** | [entrypoint.py](file:///e:/online-trader/src/online_trader/desktop/entrypoint.py)、[runtime_bootstrap.py](file:///e:/online-trader/src/online_trader/desktop/runtime_bootstrap.py)、[workbench.py](file:///e:/online-trader/src/online_trader/desktop/workbench.py)、[workbench_layout.py](file:///e:/online-trader/src/online_trader/desktop/workbench_layout.py)、`src/online_trader/desktop/workbench_ui/`、[trade_parameters_panel.py](file:///e:/online-trader/src/online_trader/desktop/trade_parameters_panel.py)、[algo_execution_panel.py](file:///e:/online-trader/src/online_trader/desktop/algo_execution_panel.py)、[market_feed_panel.py](file:///e:/online-trader/src/online_trader/desktop/market_feed_panel.py)、[reports.py](file:///e:/online-trader/src/online_trader/desktop/reports.py)、[ui_hang_monitor.py](file:///e:/online-trader/src/online_trader/desktop/ui_hang_monitor.py)、[client.py](file:///e:/online-trader/src/online_trader/desktop/runtime_client/client.py) | Qt 组件化界面展示与草稿、`CommandBus` 进程内命令关联、有界客户端 I/O、只读报表导出、UI 卡顿监控 | SDK 下单、柜台持仓/成交裁决、写执行账本、跨 boot 命令责任 |
| **Runtime 引导与生命周期** | [standalone.py](file:///e:/online-trader/src/online_trader/runtime/standalone.py)、[launch.py](file:///e:/online-trader/src/online_trader/runtime/launch.py)、[desktop_bootstrap.py](file:///e:/online-trader/src/online_trader/runtime/desktop_bootstrap.py)、[instance.py](file:///e:/online-trader/src/online_trader/runtime/instance.py)、[maintenance_policy.py](file:///e:/online-trader/src/online_trader/runtime/maintenance_policy.py)、[shutdown.py](file:///e:/online-trader/src/online_trader/runtime/shutdown.py)、[startup_metadata.py](file:///e:/online-trader/src/online_trader/runtime/startup_metadata.py) | 单机单实例锁（`RuntimeLock`）、当前 boot 临时 Journal 分配、运行模式/责任评估与无平仓维护停机、启动合约元数据校验、安全停机协调 | 除 Target Owner 外的第二个发单控制者、跨设备账号互斥锁、旧账本交接 |
| **Standalone Target Owner** | [standalone_owner.py](file:///e:/online-trader/src/online_trader/dsv_runtime/standalone_owner.py)、[owner_binding.py](file:///e:/online-trader/src/online_trader/dsv_runtime/owner_binding.py)、[standalone_commands.py](file:///e:/online-trader/src/online_trader/dsv_runtime/standalone_commands.py)、[standalone_projection.py](file:///e:/online-trader/src/online_trader/dsv_runtime/standalone_projection.py)、[server.py](file:///e:/online-trader/src/online_trader/kernel/server.py) | 当前 boot 唯一目标执行与 SDK 发送控制、IPC 命令裁决与投影适配、`SAFE_STOP_FOR_MAINTENANCE` 与安全平仓停机证据 | 用户可选的第二套执行核心、与 Legacy Kernel 并行发单 |
| **DSV 策略与订单执行内核** | [runner.py](file:///e:/online-trader/src/online_trader/dsv_runtime/runner.py)、[controller.py](file:///e:/online-trader/src/online_trader/dsv_runtime/controller.py)、[order_risk.py](file:///e:/online-trader/src/online_trader/dsv_runtime/order_risk.py)、[target_execution.py](file:///e:/online-trader/src/online_trader/dsv_runtime/target_execution.py)、[execution_planner.py](file:///e:/online-trader/src/online_trader/dsv_runtime/execution_planner.py)、[market_health.py](file:///e:/online-trader/src/online_trader/dsv_runtime/market_health.py)、[market_permissions.py](file:///e:/online-trader/src/online_trader/dsv_runtime/market_permissions.py)、[sdk_adapter.py](file:///e:/online-trader/src/online_trader/dsv_runtime/sdk_adapter.py)、[journal.py](file:///e:/online-trader/src/online_trader/dsv_storage/journal.py)、`src/online_trader/dsv_core/` | 策略信号、订单风险视图、账户级平仓预算与轮内分配、行情权限、发送前持久化、`dsv_core` 纯逻辑计算 | `dsv_core` 严禁依赖 SDK、Qt、I/O、系统时钟及 Legacy Owner |
| **可选算法执行（Opt-in）** | [algorithm_port.py](file:///e:/online-trader/src/online_trader/execution/algorithm_port.py)、[algorithm_loader.py](file:///e:/online-trader/src/online_trader/execution/algorithm_loader.py)、[algorithm_metrics.py](file:///e:/online-trader/src/online_trader/execution/algorithm_metrics.py)、`optional/algo_execution/` | 懒加载可选算法包、普通开仓（`ORDINARY_OPEN`）Adaptive 定价与 `DIRECT`/`TWAP` 分批建议、核心终审门禁与滑点/成交率指标 | 核心静态导入算法包、越过 `ExplicitOrderController` 发单、接管平仓/止损/保护/强平或独立持仓账本 |
| **只读视图、历史缓存与报表导出** | [view_process.py](file:///e:/online-trader/src/online_trader/runtime/view_process.py)、[account_cache.py](file:///e:/online-trader/src/online_trader/runtime/account_cache.py)、[export.py](file:///e:/online-trader/src/online_trader/runtime/export.py) | `runtime-view` 投影转发、`account-history.db` 柜台可重建历史与收益缓存、只读独立报表（CSV/XLSX/JSON）导出 | 订单发送、持仓权威裁决、写回执行账本 |
| **只读辅源行情接收（限定例外）** | [market_data.py](file:///e:/online-trader/src/online_trader/gateway/market_data.py)、[ctp_market.py](file:///e:/online-trader/src/online_trader/gateway/ctp_market.py)、[ctp_worker.py](file:///e:/online-trader/src/online_trader/gateway/ctp_worker.py)、[market_feed_recorder.py](file:///e:/online-trader/src/online_trader/gateway/market_feed_recorder.py)、[market_feed.py](file:///e:/online-trader/src/online_trader/dsv_runtime/market_feed.py) | 可选独立只读子进程接收 CTP `MdApi` 行情，经有界非阻塞通道供 Owner 旁路对照（P1/P2 匹配统计与配额有界录制），不影响主行情与交易链 | 创建 `TraderApi`、下单/撤单、写临时 Journal、修改账户事实或绕过既有健康/权限门禁 |
| **受管更新与发行** | [updates.py](file:///e:/online-trader/src/online_trader/updates.py)、[update_install.py](file:///e:/online-trader/src/online_trader/update_install.py)、[update_ui.py](file:///e:/online-trader/src/online_trader/desktop/update_ui.py) | GitLab/极狐版本发现与校验下载、非独立更新载荷校验、静默期 `versions/` 原子切换 | 交易权与下单控制、修改或迁移根目录 `runtime/` 配置与账本 |
| **离线 QA 与场景引擎** | `qa/dsv_parity/`、`qa/scenario_engine/`、`qa/market_data/`、[test_runner.py](file:///e:/online-trader/qa/test_runner.py)、[fake_broker.py](file:///e:/online-trader/qa/target_owner/fake_broker.py)、[offline_endpoint.py](file:///e:/online-trader/src/online_trader/dsv_runtime/offline_endpoint.py) | 冻结 fixture 与录盘行情（`MARKET_REPLAY_FIXTURE/1`）回放、QA 专用 Owner 子进程、故障注入/压力测试与虚拟时钟仿真 | 接入生产在线 SDK 模式、替代实盘/实包验收 |
