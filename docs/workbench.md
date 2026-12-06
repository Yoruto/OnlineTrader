# 产品功能与桌面工作台交互

Trading Workbench（`WorkbenchWindow` / `WorkbenchLayout`）是 Standalone Trading Runtime 的唯一图形控制面，定位为**只读投影与本机控制客户端**。

工作台展示组件位于 `desktop/workbench_ui/`，各组件管理自己的控件和局部显示状态。布局负责组装，从同一已接受快照传入所需字段。`SessionHoursPanel` 消费已绑定的交易时段或既有日历预览。`OrdersPanel` 管理当前委托、自有成交和自有历史订单，按当前账户及 boot 提供可见选择中的子单 ID。窗口沿既有命令通道核对并提交撤单。`MarketOverview` 管理行情表的合约选择、策略解释和原生分钟图，并向工作台提供行情告警摘要。迁移顺序、兼容与回退说明见 [工作台组件化方案](plans/workbench-componentization.md)。

`RunLogSource` 按会话解析日志，`DiagnosticsPanel` 管理筛选、显示和刷新。`AccountHistoryPanel` 管理分页查询、历史筛选和延迟刷新。`ManualTradingPanel` 管理表单和当日交易记录的选中身份，Window 负责确认与提交。确认退出后通过外壳入口停止这些组件的定时器。

`ParameterWorkspace` 管理运行配置的显示基线、未保存草稿、模板与偏移预览。Window 负责保存命令、回执和启动配置。`MarketReads` 在 GUI 线程分发共享 Worker 返回的目录、参考行情和偏移数据，账户重置时作废在途结果。`AccountSettingsPanel` 消费 Window 提供的脱敏账户选项及显示状态，负责账户选择和界面偏好。

`ConnectionMonitorPanel` 管理账户状态、柜台资金和品种状态展示。工作台通过命名入口导航到相应明细。`EquityPanel` 消费账户历史的每日权益，管理会话采样、筛选与曲线导出。

`StrategyPositionsPanel` 管理策略持仓的选择、保护详情和近期记录，并向委托组件提供当前会话的关联周期。`HomeAttentionPanel` 按已接受投影和窗口生命周期显示风险提示，由布局协调详情导航。运行态操作的权限查询和提交沿用 Window 与 Runtime Client 的边界。新增界面逻辑由相应功能组件负责。组件通过显式参数、信号或回调交换数据，Qt 控件在 GUI 线程更新，定时器和 Worker 由创建方停止或取消。

---

## 1. 入口与单实例行为

- **统一启动**：`online-trader-desktop --runtime-root <目录>` 或便携版双击 `OnlineTrader.exe`。
- **单机单实例**：同一 Windows 主机最多运行一个 Runtime 与一个附着的 Workbench；重复启动只唤醒已有窗口，不得绕过锁另建 Owner 或控制面。
- **同用户通道安全**：Named Pipe 控制通道仅接受启动 Runtime 的同一 Windows 交互用户 SID（拒绝 `LocalSystem` 等其他 SID）。UI 不展示或读取操作员 ID/令牌。

---

## 2. 命令总线（CommandBus）与状态边界

```text
用户操作 ─► 页面校验快照与 Capability ─► CommandBus (进程内关联, 上限64条)
  ─► Named Pipe ─► Runtime 重新核对(账号/boot/revision/能力/风险) ─► Owner 执行/拒绝 ─► 按原 command_id 回执
```

- **进程内关联**：`CommandBus` 仅在当前 Workbench 进程内保留未决命令关联，不写入 `QSettings` 或注册表；Workbench 或 Owner 重启后重新拉取基线，不继承旧进程 pending 责任。
- **超时不重发**：超时或断线不等于失败，只允许查询原 `command_id`，严禁自动重发。
- **乐观并发（OCC）**：`MANUAL_CLOSE` 与 `MANUAL_CLOSE_ALL` 必须携带 `target_revision`（缺失报 `E_SCHEMA`，过期报 `E_REVISION_CONFLICT`）。
- **运行中热保存**：支持在运行中提交 `SAVE_DSV_PARAMETERS` 热更新策略参数（经 Runtime 校验并递增配置 revision）。

---

## 3. 投影状态、过期放行与柜台核对提示

- **全账户一致展示与二元归属原则**：首页统一展示“账号实际持仓（Actual） vs 策略目标持仓（Desired/Target）”及待收敛动作（含非配置合约待清仓项），不将外部持仓标为阻挡故障。按照 [AGENTS.md](../AGENTS.md) §3 第 9–10 条原则，委托、订单与持仓仅按**本机记录的人工操作**与**非人工操作（无论是否由本机策略进行）**两类进行区分处理；只要账号数据正常、行情正常、策略正常，核对或归属判断类问题不得阻塞交易进行（存量工作台提示项与该目标原则的改造边界见 [runtime.md](runtime.md)）。
- **投影过期与 `OWNER_RECHECK_OPERATIONS`**：
  - 当客户端处于 `STALE` / `SYNCHRONIZING`（界面未更新/正在重连）时，阻止开新仓、启动策略、修改参数等依赖最新完整快照的操作；
  - 若已有目标归属基线且未断连/存储故障（`E_STORAGE`），仍放行降风险操作（停策略、暂停开仓、撤单、人工平仓、全平并停止、重新核对），由 Owner 按最新实态裁决；
  - 客户端不得把界面投影过期误判为“Owner 行情滞后”；仅当 Owner 明确返回 Standalone 的 `QUOTE_AGE` / `FEED_HEALTH_BLOCK` / `MARKET_FEED_<status>`（或 Legacy 路径的 `DSV_QUOTE_AGE_EXCEEDED`）时显示行情滞后或断流提示。
- **四档故障与核对引导**：明确区分自动同步（无需操作）、跨交易日未结异常委托（`CROSS_DAY_MANUAL_REVIEW_REQUIRED`，禁用常规核对并引导查看异常委托执行跨日人工处置）、启动证据待核对（`STARTUP_EVIDENCE_PENDING`，单合约隔离展示实仓与缺失原因，提供“重新核对”刷新证据及前往持仓明细选择方向、归属和数量的人工平仓入口，且不清除未确认成交或业务日停限制）、持久 Owner/时钟故障（显示具体原因与“重新核对”，主动核对后台异步执行不阻塞交易循环）、本机 `UNKNOWN` 委托（保留占量责任、引导查看委托而不诱导重发）、反向外部挂单阻塞保护平仓（`EXTERNAL_ORDER_PRICE_CONFLICT`，提示人工撤除外部挂单）及非对齐/外部持仓。
- **断线重连提示**：运行中失联时底部显示已等待时间与 30 秒重试倒计时，支持“立即重连”查询原执行器状态。
- **左侧导航分区（`WorkbenchLayout`）**：统一组织为 5 个一级分区——`交易工作台`（行情监控、策略持仓）、`订单与成交`（当前委托、自有成交、自有历史订单、账号委托历史、账号成交历史、对账与报表、手动下单）、`策略参数`（监控合约、交易参数与模板、偏移计算、算法执行）、`日志与诊断`（运行事件、连接与行情含 `MarketFeedMonitorPanel` 双行情只读对照面板、命令回执）、`账户与设置`（账户、系统设置、品种信息及可选软件更新）。`MarketFeedMonitorPanel`（[market_feed_panel.py](../src/online_trader/desktop/market_feed_panel.py)）以北京时间毫秒级格式按既有投影节拍做单元格增量刷新（隐藏标签页时延后刷新），不直接读取原始录制文件。

---

## 4. 托盘、账户冷切换与退出生命周期

- **关闭窗口（`X`）**：默认最小化到托盘，Runtime Owner 继续在后台维持订单与保护责任。
- **监控态账户冷切换**：在 `MONITORING`（无本机活跃交易责任）下，可在保持 Workbench 打开的前提下经 `SAFE_STOP_FOR_MAINTENANCE` 安全退出旧账户 Runtime 并拉起新账户 Runtime，绝不触发平仓。
- **显式退出**：从托盘选择「退出 OnlineTrader」（或关闭托盘驻留后点 `X`），触发受控安全停机核对：
  - 若无持仓与活动委托，自动安全停机；
  - 若存在持仓或在途委托，需用户确认「全部平仓并停止（`FLATTEN_THEN_STOP`）」；
  - Qt 进程必须等待目标 Owner 与 `runtime-view-process` 完全退出后才结束。若用户取消或停机失败，保持窗口与原保护不变。
- **子进程隔离与 UI 卡顿监控**：Workbench 或 `runtime-view-process` 崩溃时，Owner 独立保持既有责任；`runtime-view` 按有界策略重启，绝不新建第二个 Owner。内置 `UiHangMonitor` 后台线程每 1 秒巡检主线程心跳（默认 5 秒卡顿阈值），触发时异步落盘 `ui-hang-diagnostics.jsonl` 与 `ui-hang-faulthandler.log`（不阻塞交易）。

---

## 5. 策略参数、模板、算法配置与只读报表导出

- **交易参数面板（`TradeParametersPanel`）与草稿保护**：
  - 在「策略参数 → 监控合约」双击合约行或点击「编辑合约参数」。「常用偏移」设置开仓、止损、止盈点数，「进阶参数」设置下单手数、半仓比例、滞回点和候选换月合约。
  - Runtime 支持热保存且没有待重启配置时，编辑已监控合约可点「保存此合约」。工作台仅将该行合并到当前运行配置，保留其他本地草稿，生效以 Runtime 回执为准。新增、更换合约代码、批量导入或编辑待启动配置仍在列表核对后点击「保存参数」。
  - 全局交易参数、模板及本软件业务参数文件的导入导出位于「交易参数与模板」。导入仅更新草稿，显式保存后才提交。工作台的「偏移计算」页继续提供独立的计算预览。
  - 将交易参数组织为 5 张语义卡片（资金与风控、开仓与时间窗口、止盈/止损与利润保护、滑点与执行偏好、可折叠高级参数），支持开关联动禁用、`需重启` 标记及底部吸顶保存/撤销栏；
  - `SymbolEditorDialog`（与配置、导入及 Runtime 统一复用 `MAX_SYMBOLS = 64`，支持异步合约目录联想与统一合约有效期/交易所归属校验）与 `ParameterEditorDialog` 均采用非阻塞 `open()` 打开并实施单实例保护；
  - **多合约上限与运行排障备忘**：
    - 全链路上限已统一复用 `configuration/dsv.py` 中的 `MAX_SYMBOLS = 64`（覆盖 `DsvProfile`、CSV/XLSX 导入、`SymbolEditorDialog`、保存校验、`startup_metadata.py`、`desktop_bootstrap.py`、`standalone_commands.py` 与 `runner.py`；`ctp_market.py` 默认行情槽位上限为 `256`）；
    - 运行侧影响：CTP 行情可承载 20+ 合约，但若使用天勤（TqSdk）免费账号需留意上游并发订阅/K 线配额；策略开启 `aggressive_mode` 时，界面「建议手数」按监控品种总数均分保证金上限，品种增加会导致单品种建议手数按比例下降；
    - 布局稳定性约束：`监控合约` 与 `交易参数与模板` 不套外层 `QScrollArea`（表格及参数面板各自内部滚动），`symbol_grid` 禁止在高频快照更新列混用 `ResizeToContents` 与 `Stretch`，动态状态 `QLabel` 使用 `QSizePolicy.Ignored`，表单弹窗 `QScrollArea` 禁用横向滚动条并固定纵向滚动条占位，防止动态显隐或快照刷新引发布局左右抖动；
  - 远端 Runtime 配置变化时保留本地未保存草稿并提示同步冲突警告，阻止静默覆盖未保存编辑或带非法输入应用偏移计算结果；Workbench 重启附着运行中 Runtime 时自动检测磁盘已保存的下次启动配置（`OnlineTrader-overrides.json`）并保留“已保存待下次重启生效”提示，若本地启动配置损坏则显式告警且不静默覆盖。
- **33 项模板与批量 `.xlsx` / `.csv`**：模板应用与整批合约 Excel（`symbol_xlsx.py`，8 列 `品种列表` 工作表，内置大小/公式/实体安全限额）或 CSV（含第 9 列换月候选）导入/导出仅生成界面预览值，不直接授予交易权、修改生效配置或覆盖保护计划；模板编辑要求显式预期 revision，并在账本外追加不可变局部历史。
- **DSV 偏移计算器**：基于显式离线日线序列标识与截止交易日计算，严禁推断实盘行情完整性或以今日未完结 K 线作回退；计算与参数应用均绑定数据哈希与预览哈希。
- **可选算法执行面板（`AlgoExecutionPanel`）**：展示当前运行态加载状态与回退原因，编辑全局与合约级覆盖参数并保存至 `<runtime-root>/algo-execution.json`（仅作用于普通开仓，默认关闭），并在底部只读展示计划成交率、定向滑点（Tick）与改价/子单统计。
- **独立只读报表与导出（`StandaloneReportsWindow`）**：以 SQLite 只读模式查询 `account-history.db` 并展示资金曲线与 4 张明细表，支持通过后台 `QThread` 导出当前表 CSV（含公式注入转义）、完整 5 表 Excel、DSV 风格单日 5 表日报 Excel 及完整 JSON（`STANDALONE_ACCOUNT_REPORT/1`）。

Standalone 工作台支持在 DISARMED 时逐笔确认人工开仓。确认窗口展示账户、交易日、合约、方向、数量及限价。每次确认只授权当前委托。旧版本缺少可核对的人工来源记录，升级后这部分仓位按外部仓参与收敛。
