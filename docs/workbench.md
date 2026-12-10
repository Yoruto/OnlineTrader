# 产品功能与桌面工作台交互

Trading Workbench（`WorkbenchWindow` / `WorkbenchLayout`）是 Standalone Trading Runtime 的唯一图形控制面，定位为**只读投影与本机控制客户端**。

## 1. 壳层与组件化架构（`workbench_shell/` + `workbench_ui/`）

- **壳层协调模块（`src/online_trader/desktop/workbench_shell/`）**：将窗口编排逻辑拆分为独立模块，并通过 `host.py` 声明显式 `WorkbenchHost` / `MarketLayoutHost` 协议契约：
  - `commands.py`：策略启停、手动开平仓、撤单、核对与 OCC `target_revision` 绑定；
  - `runtime_bridge.py`：IPC 附着/分离、在途命令追踪、断连恢复与投影过期判定；
  - `maintenance.py`：无平仓维护停机、参数保存重启、账户冷切换与安全更新重启；
  - `session_tools.py`：账户选择器、定时启动与辅助工具窗口；
  - `market_reads_coordinator.py`（`WorkbenchMarketCoordinator`）：合约目录缓存与有界排队的参考行情/偏移读取。
- **独立展示组件与后台 Worker（`src/online_trader/desktop/workbench_ui/`）**：
  - 核心面板：`MarketOverview`（行情表、策略解释、原生分钟图与告警摘要）、`StrategyPositionsPanel`、`OrdersPanel`、`AccountHistoryPanel`（分页查询、延迟刷新与 `history_sync_status` 同步状态摘要；「同步历史结算单」按所选起止日同步，两端均选「全部」时同步最近 5 个已结束交易日。「全量同步」按可用交易日历回溯）、`ManualTradingPanel`、`ParameterWorkspace`、`AccountSettingsPanel`、`ConnectionMonitorPanel`、`EquityPanel`、`DiagnosticsPanel`、`SessionHoursPanel`、`HomeAttentionPanel`、`MarketFeedMonitorPanel`；
  - 后台卸载与纯视图状态：`log_worker.py`、`export_worker.py` 将日志解析与报表导出移出 GUI 线程，`view_state.py` 收敛纯显示态计算；
  - **静态导入边界**：`scripts/static_gate.py` 中的 `WORKBENCH_SHELL_MODULES` 禁止 `desktop/workbench_ui/*` 反向导入壳层或客户端模块（`workbench`、`workbench_layout`、`workbench_shell`、`runtime_client`、`runtime_bootstrap`）；组件通过显式参数、信号或回调交互，Qt 控件严格在 GUI 线程更新，定时器与 Worker 由创建方在确认退出后停止。

---

## 2. 入口、单实例与命令总线（CommandBus）

- **统一启动与单机单实例**：`online-trader-desktop --runtime-root <目录>` 或便携版双击 `OnlineTrader.exe`；同一 Windows 主机最多运行一个 Runtime 与一个附着的 Workbench，重复启动只唤醒已有窗口（`workbench_instance.py:try_activate_existing_workbench()`）。
- **同用户通道安全**：Named Pipe 控制通道仅接受启动 Runtime 的同一 Windows 交互用户 SID（拒绝 `LocalSystem` 等其他 SID），UI 不展示或读取操作员 ID/令牌。
- **CommandBus 状态边界**：
  ```text
  用户操作 ─► 页面校验快照与 Capability ─► CommandBus (进程内关联, 上限 64 条)
    ─► Named Pipe ─► Runtime 重新核对(账号/boot/revision/能力/风险) ─► Owner 执行/拒绝 ─► 按原 command_id 回执
  ```
  - 仅在当前 Workbench 进程内保留未决命令关联，不写入 `QSettings` 或注册表；重启后重新拉取基线，不继承旧进程 pending 责任；
  - 超时或断线不等于失败，只允许查询原 `command_id`，严禁自动重发；
  - **乐观并发（OCC）**：`MANUAL_CLOSE` 与 `MANUAL_CLOSE_ALL` 必须携带 `target_revision`（缺失报 `E_SCHEMA`，过期报 `E_REVISION_CONFLICT`）；
  - 支持在运行中提交 `SAVE_DSV_PARAMETERS` 热更新策略参数（经 Runtime 校验并递增 `config_revision`）。

---

## 3. 投影状态、二元归属与过期放行

- **全账户一致展示与二元归属**：
  - 首页统一展示「账号实际持仓（Actual） vs 策略目标持仓（Desired/Target）」及待收敛动作（含非配置合约待清仓项），不将非人工持仓标为阻挡故障；
  - `OrdersPanel`、`ManualTradingPanel` 与 `workbench_shell/commands.py` 严格统一为**「本机人工」与「非人工」**二元来源标签与筛选（含 `MANUAL_OPEN` / `MANUAL_PENDING_CLOSE` 正确归为「本机人工」），不额外拆分阻断性归属分类；
  - 历史 `DISPOSE_STARTUP_PENDING_POSITION` 命令已退役（提交时返回 `E_REVISION_CONFLICT` 引导刷新工作台并直接使用普通手动平仓入口）。
- **投影过期与 `OWNER_RECHECK_OPERATIONS`**：
  - 客户端处于 `STALE` / `SYNCHRONIZING` 时，阻止开新仓、启动策略、修改参数等新增风险操作；
  - 若已有目标归属基线且未断连/存储故障（`E_STORAGE`），放行降风险操作（停策略、暂停开仓、撤单 `CANCEL_SELECTED`、人工平仓 `MANUAL_CLOSE` / `MANUAL_CLOSE_ALL`、全平并停止、重新核对），由 Owner 按最新实态裁决；
  - 不得把界面 `STALE` 误判为「Owner 行情滞后」；仅当 Owner 明确返回 Standalone 的 `QUOTE_AGE` / `FEED_HEALTH_BLOCK` / `MARKET_FEED_<status>`时显示行情滞后或断流提示。
- **状态提示与断线重连**：
  - 新 Boot 和换日后界面显示 `NOT_STARTED`，Owner 同步柜台事实并预览实仓、人工保护目标和差额。用户点击「启动策略」后才按现有收敛预算处理遗留非人工仓；界面重开及同 Boot 重连保留已有策略状态。旧单的本地过期与柜台撤单分别核对，详见 [换日规范](day-rollover.md)。
  - 运行中失联时底部显示已等待时间与 30 秒重试倒计时，支持「立即重连」查询原执行器状态。也可在「账户与设置 → 账户」使用「重新连接 Runtime」。
- **左侧导航分区（`WorkbenchLayout`）**：5 个一级分区——`交易工作台`（行情监控、策略持仓）、`订单与成交`（当前委托、自有成交、自有历史订单、账号成交历史、对账与报表、手动下单）、`策略参数`（监控合约、交易参数与模板、偏移计算、算法执行）、`日志与诊断`（运行事件、双行情源对照（`MarketFeedMonitorPanel`，只读）、持仓归属处置、命令回执）、`账户与设置`（账户、系统设置、品种信息及可选软件更新）。`MarketFeedMonitorPanel` 按北京时间毫秒级格式做增量刷新（隐藏标签页延后刷新），不直接读取原始录制文件。

- 「手动下单」的「当日委托」子页提供「撤所选委托」，「当前持仓」子页提供「平所选持仓」和「批量平仓」。批量平仓按当前可平清单确认。快捷开仓用对手价生成限价，并在提交前显示实际限价供用户确认。
- 「手动下单」的连接、下单、行情盘口、资金和明细操作区固定显示。委托、成交及持仓记录在各自的表格内滚动。完整连接信息可通过「状态详情」查看。

---

## 4. 托盘、账户冷切换与退出生命周期

- **关闭窗口（`X`）**：默认最小化到托盘，Runtime Owner 继续在后台维持订单与保护责任。
- **监控态账户冷切换**：在 `MONITORING`（无本机活跃交易责任）下，保持 Workbench 打开，经 `SAFE_STOP_FOR_MAINTENANCE` 安全退出旧账户 Runtime 后再拉起新账户 Runtime，绝不触发平仓。
- **显式退出**：从托盘选择「退出 OnlineTrader」（或关闭托盘驻留后点 `X`），无持仓与活动委托时自动安全停机；存在持仓或在途委托时须用户确认 `FLATTEN_THEN_STOP`；Qt 进程必须等待 Owner 安全退出后才结束。
- **子进程隔离与 UI 卡顿监控**：Workbench 崩溃时 Owner 保持既有责任；内置 `UiHangMonitor` 后台线程每 1 秒巡检主线程心跳（默认 5 秒阈值），触发时异步落盘 `ui-hang-diagnostics.jsonl` 与 `ui-hang-faulthandler.log`。

---

## 5. 策略参数、模板、算法配置、人工开仓与只读报表

- **账号历史与今日成交同步**：SimNow 的「同步历史结算单」在后台查询权威交易日历和已结束交易日的官方结算单。手动同步时使用所选日期区间，两端均选「全部」时同步最近 5 个已结束交易日。定时同步（默认日盘收盘 `15:00`）同时执行统一的今日成交同步（`sync_today_trades`）与最近 5 个已结束交易日官方结算单同步；「全量同步」回溯最近 365 个自然日内已结束的交易日。本机开/平仓成交发生时亦通过单写者异步落盘至 `account-history.db` 作为保底（仅写入已确认交易日的成交，官方结算单到达后按交易日原子覆盖）。当前交易日的报表委托来自实时账户数据。

- **交易参数面板（`TradeParametersPanel`）与草稿保护**：
  - 在「策略参数 → 监控合约」双击合约行或点击「编辑合约参数」（常用偏移 / 进阶参数）；支持热保存且无待重启配置时可点击「保存此合约」单行合并提交，保留其他本地草稿；新增/更换合约代码、批量导入或编辑待启动配置在列表核对后点击「保存参数」；
  - 全局参数组织为 5 张语义卡片，支持开关联动禁用、`需重启` 标记与底部吸顶保存/撤销栏；远端配置变化时保留本地未保存草稿并提示同步冲突警告，重启附着运行中 Runtime 时检测磁盘 `OnlineTrader-overrides.json` 并展示待生效提示；
  - `SymbolEditorDialog` 与 `ParameterEditorDialog` 均采用非阻塞 `open()` 打开并实施单实例保护；全链路合约上限统一复用 `configuration/dsv.py` 中的 `MAX_SYMBOLS = 64`（覆盖 `DsvProfile`、CSV/XLSX 导入、`SymbolEditorDialog`、保存校验与 Runtime；`ctp_market.py` 行情槽位默认 `256`）；
  - **布局稳定性约束**：`监控合约` 与 `交易参数与模板` 不套外层 `QScrollArea`，`symbol_grid` 禁止在高频更新列混用 `ResizeToContents` 与 `Stretch`，动态状态 `QLabel` 使用 `QSizePolicy.Ignored`，表单弹窗 `QScrollArea` 禁用横向滚动条并固定纵向滚动条占位。
- **33 项模板、批量导入与偏移计算**：模板应用、整批 `.xlsx`（`symbol_xlsx.py`）/ `.csv` 导入与 `OffsetCalculatorDialog` 仅生成预览值，绑定数据哈希与预览哈希，严禁直接授予交易权、覆写保护计划或以今日未完结 K 线作回退。
- **逐笔确认人工开仓**：Standalone 工作台支持在 `DISARMED` 时逐笔确认 `MANUAL_OPEN`（展示账户、交易日、合约、方向、数量与限价，每次仅授权当前委托），并登记至本机人工来源库；缺少本机人工来源记录的历史仓位统一按**非人工持仓**参与收敛。
- **可选算法执行面板（`AlgoExecutionPanel`）**：展示运行态加载状态与回退原因，编辑全局与合约级覆盖参数并保存至 `<runtime-root>/algo-execution.json`（仅作用于普通开仓，默认关闭），只读展示计划成交率、定向滑点与子单统计。
- **独立只读报表与导出（`StandaloneReportsWindow`）**：「对账与报表」页首提供「盈亏报表」、「导出日报」与「同步今日成交」（与日盘收盘自动同步共用 `sync_today_trades` 接口，查询当前账户成交数据并写入本地 `account-history.db` 供后续筛选与导出；导出本身直接导出现有筛选结果，不重新查询柜台）。「显示权益曲线」只控制曲线及其筛选、导出控件。独立窗口以 SQLite 只读模式查询 `account-history.db` 展示资金曲线与明细表，经后台 `QThread` 导出当前表 CSV（含公式注入转义）、完整 5 表 Excel、DSV 风格单日 5 表日报 Excel 及完整 JSON（`STANDALONE_ACCOUNT_REPORT/1`）。
- 工作台权益曲线按交易日显示。当前交易日有有效盘中权益时，用最近一笔有效权益代表当天。PNG 对应当前图形，CSV 对应当前已显示的日期及权益记录，并标明盘中权益来源。
