# OnlineTrader 项目交接文档

> [!NOTE]
> 本文档面向接手 OnlineTrader 开发、测试、运维与发版的工程师，汇总当前版本基线、架构全景、核心模块地图、日常工作流、发版凭据约定、演进路线与高频排障要点。具体规则合同以各专项文档及 [AGENTS.md](../AGENTS.md) 为准。

---

## 1. 项目概况与当前基线

- **产品定位**：独立 Windows 期货交易桌面软件，默认以 **Standalone Trading Runtime** 作为运行与交付路径（执行器与界面进程解耦，期货账户为唯一持仓/资金/委托/成交权威）。
- **当前版本**：`0.1.0.dev50`（见 [pyproject.toml](../pyproject.toml) 与 [\_\_init\_\_.py](../src/online_trader/__init__.py)）
- **Git 分支与基线**：
  - 主分支：`main`
  - 最近提交：`546ba67`（`test(runtime): add order execution invariants and update unified execution tests`）
  - **工作区未提交变更提醒**（截至 2026-12-02）：当前工作区包含待提交的执行与测试加固改动（`controller.py`、`execution_planner.py`、`order_risk.py`、`standalone_projection.py`、`offline_workbench.py`、`qa/test_manifest.json` 及 5 个测试文件），主要涉及：
    1. 反向外部挂单与保护/分离减仓价格对敲时阻断发单并上抛 `EXTERNAL_ORDER_PRICE_CONFLICT` 提示人工撤单；
    2. 精细化 `OrderRisk` 的 `cancel_retry_eligible` / `cancel_coverage_qty`（仅 `ALIVE`、非 `sync_missing`、非 `SEND_POSSIBLE` 的在途撤单计入超额撤单覆盖）；
    3. 补强 `tests/test_order_execution_invariants.py` 等不变量回归测试。
    接手后请先执行 `git status` / `git diff` 决定是否评审后提交。
- **技术栈与锁定依赖**：
  - Python `>=3.13,<3.14`（见 `.python-version`）
  - 桌面端：`PySide6==6.8.2.1`
  - 行情与模拟/交易适配：`tqsdk==3.10.5`
  - 可选只读 CTP 辅源：`openctp-ctp==6.7.11.0`（`[project.optional-dependencies] ctp-md`）
  - 校验与开发工具：`jsonschema==4.26.0`、`referencing==0.37.0`、Ruff（锁定于 [requirements-dev.lock](../requirements-dev.lock)）
  - 测试规模：158 个 `tests/test_*.py` 测试模块 + 19 个去重离线 E2E 场景 + 录盘回放场景引擎（`qa/scenario_engine/`）

---

## 2. 架构全景与必须死守的红线

### 2.1 运行时拓扑（Standalone Trading Runtime）

```text
用户 (Windows 交互桌面)
  │
  ├─► Trading Workbench (PySide6, desktop/workbench_ui/)
  │      │ 只读投影展示 / CommandBus 本机命令提交 / 只读报表导出 / UI 卡顿监控
  │      │ Named Pipe (仅同 Windows 交互用户 SID)
  │      ▼
  ├─► runtime-view-process (runtime/view_process.py)
  │      │ 只读视图投影转发（崩溃可重启，无交易权）
  │      ▼
  └─► StandaloneDsvOwner (dsv_runtime/standalone_owner.py) ── 本机唯一发单控制者
         ├── DsvSession + TargetExecution + OrderRisk + ExecutionPlanner
         ├── ExplicitOrderController (commit-before-send / UNKNOWN 占量 / 单活线程探测)
         │     └─► [可选] AlgorithmPort (懒加载 optional/algo_execution，仅 ORDINARY_OPEN)
         ├── 临时 Journal (SQLite，仅当前 boot 存活，退出即删除)
         ├── DsvSdkAdapter (TqSdk 行情/账户/委托/成交)
         │     └─► [可选] MarketFeedManager ◄── 独立只读 CTP MdApi 子进程 (gateway/ctp_worker.py)
         └── BrokerHistoryWriter ──► account-history.db (可重建缓存，WAL 一致性读取)
```

### 2.2 四条执行路径边界

| 路径 | 入口 | 说明 |
| --- | --- | --- |
| **Standalone Trading Runtime（默认）** | `OnlineTrader.exe` / `online-trader-desktop --runtime-root <dir>` | 唯一默认开发、验收与交付路径；启动默认 `DISARMED`。 |
| **Legacy（仅显式维护）** | `simulation run`、`dsv run`、`simnow run` | 历史路径，禁止作为默认入口，不得将 Legacy 检查硬搬进 Standalone。 |
| **Replacement candidate** | `dsv replacement-run`、`simnow replacement-run` | `DsvSession + ExplicitOrderController + Journal + DsvSdkAdapter` 对照路径。 |
| **Isolated QA** | `offline-dsv`、`qa/dsv_parity/`、`qa/test_runner.py` | 离线 `FakeBroker` 与录盘回放，严禁接入生产在线模式。 |

### 2.3 不可违背的 7 条交易安全红线

1. **单 Owner / 单 Sender / 单 SQLite 写者**：同一台 Windows 主机最多一个 Runtime；临时 Journal 退出即删除，严禁跨 boot 交接。唯一已批准例外是仅含 CTP `MdApi` 的独立只读行情子进程（严禁创建 `TraderApi`、访问控制管道或写执行库）。
2. **柜台权威与 `DISARMED` 安全**：柜台是持仓、委托、成交、资金唯一权威；`DISARMED` 期间只同步事实、执行 Plan B 推算并预览，**零自动发单/撤单**。
3. **`commit-before-send` 与 `UNKNOWN` 占量**：发单/撤单前必先落盘临时 Journal；SDK 异常或结果未知（`SEND_POSSIBLE`/`UNKNOWN`）保留最大剩余占量直至核对。撤单未终态不释放占量。
4. **控制通道隔离**：仅通过同 Windows 交互用户的 Workbench Named Pipe 提交交易命令；CLI 与公开 API 只读；忽略已废弃的 `runtime-control.json`、`private/operators.json`、watchdog 与 handoff 文件。
5. **预览与配置边界**：33 项模板、批量 `.xlsx`/`.csv` 导入、偏移计算器（`offset_calc`）仅生成预览，不直接授予交易权或覆盖保护计划。
6. **可选模块零入侵与 Fail-Closed**：`optional/algo_execution/` 核心零静态导入、默认关闭、仅作用于 `ORDINARY_OPEN`（严禁介入平仓/止损/保护/收敛）；可选 CTP 辅源默认 `TQ_ONLY`，异常/崩溃绝不影响主交易链。
7. **禁止导入原版资产**：严禁导入 V7、vnpy、DSV 原版程序及其凭据、数据库或运行环境（由 `scripts/static_gate.py` 强制守卫）。

---

## 3. 核心子系统与源码地图

| 子系统 | 关键路径 | 职责与现状 |
| --- | --- | --- |
| **DSV 纯策略核** | `src/online_trader/dsv_core/` | 纯确定性策略计算（入场、手数、价格、保护、月停、统计），零 SDK/Qt/I/O/系统时钟依赖。 |
| **统一订单风险与执行规划** | `src/online_trader/dsv_runtime/` (`order_risk.py`, `execution_planner.py`, `target_execution.py`, `controller.py`, `runner.py`) | 同一事务内接收原生事实、核算账户级平仓预算（SHFE/INE 分今昨仓、外部平今证明）、按优先级（撤单 → 强平/止损 → 其他保护/人工平仓 → 账户收敛 → 普通开仓）分配并 `commit-before-send`。 |
| **核对探测与跨日恢复** | `dsv_runtime/controller.py`, `dsv_runtime/sdk_adapter.py`, `dsv_runtime/startup_inference.py` | 严格单活线程异步探测状态机、同 boot 正向存在性持久化（`broker_presence_observed`）、Scheme A 跨交易日受限人工恢复（`CROSS_DAY_MANUAL_REVIEW_REQUIRED`、全局停开、trade-first 推翻）、Plan B 启动目标推算。 |
| **行情健康与市场权限** | `dsv_runtime/market_health.py`, `dsv_runtime/market_permissions.py`, `scheduling/` | Feed/合约双层健康状态机、`QUOTE_AGE` 仅门禁新开仓不阻断平仓/撤单、集合竞价与连续交易权限、`BROKER_MARKET_PHASE` 退避、NTP 单调时钟锚点。 |
| **可选只读双行情源（P0–P2）** | `gateway/market_data.py`, `gateway/ctp_market.py`, `gateway/ctp_worker.py`, `gateway/market_feed_recorder.py`, `dsv_runtime/market_feed.py` | `<runtime-root>/market-data.json` 配置；独立只读 CTP `MdApi` 子进程；对称有界窗口匹配、P50/P95/P99 延迟与价差统计、配额有界录制；当前仅开放 `TQ_ONLY` / `DUAL_OBSERVE`。 |
| **可选算法执行（Adaptive + TWAP）** | `execution/algorithm_port.py`, `execution/algorithm_loader.py`, `execution/algorithm_metrics.py`, `optional/algo_execution/` | `<runtime-root>/algo-execution.json` 配置；核心懒加载与终审门禁；`DIRECT`/`TWAP` + `PATIENT`/`NORMAL`/`AGGRESSIVE`；`VWAP`/`POV` 预留拒绝。 |
| **组件化桌面工作台** | `desktop/workbench.py`, `desktop/workbench_layout.py`, `desktop/workbench_ui/*`, `desktop/trade_parameters_panel.py`, `desktop/algo_execution_panel.py`, `desktop/market_feed_panel.py`, `desktop/reports.py`, `desktop/ui_hang_monitor.py` | 19+ 独立 UI 组件（行情、策略持仓、委托、账户历史、手动下单、参数中心、双行情监控、算法配置、诊断、权益曲线等）；进程内 `CommandBus`；UI 卡顿监控；托盘驻留与无平仓账户冷切换。 |
| **Runtime 引导与维护停机** | `runtime/standalone.py`, `runtime/launch.py`, `runtime/desktop_bootstrap.py`, `runtime/maintenance_policy.py`, `runtime/shutdown.py`, `runtime/startup_metadata.py` | 单实例锁、`MONITORING`/`TRADING`/`DRAINING` 派生、`SAFE_STOP_FOR_MAINTENANCE` 无平仓停机、启动合约元数据聚合校验。 |
| **持久化与只读报表导出** | `dsv_storage/journal.py`, `runtime/account_cache.py`, `runtime/export.py` | 临时执行 `Journal`（退出删除）；`account-history.db` 统一 WAL checkpoint 一致性读取与 CSV/XLSX/JSON 导出。 |
| **诊断与自动更新** | `diagnostics/`, `updates.py`, `update_install.py`, `desktop/update_ui.py` | 旁路脱敏事件记录、盘后切片与退出独立上报；GitLab/极狐受管更新下载、校验与 `versions/` 原子切换/回退。 |

---

## 4. 本地开发与日常验证工作流

### 4.1 环境与启动

```powershell
# 1. 启动源码开发态工作台（自动选取桌面最新 *-Runtime-Configured/runtime）
.\scripts\start-dev-runtime-workbench.ps1

# 或显式指定 runtime 目录
.\.venv\Scripts\python.exe -m online_trader.desktop.entrypoint --runtime-root <目录>
```

### 4.2 日常必跑静态检查（不连柜台、不运行测试、不自动改码）

```powershell
# 字节码编译检查（日常改动默认要求）
.\.venv\Scripts\python.exe -X utf8 -m compileall -q src tests qa

# 只读静态架构与 Ruff 门禁（检查禁止导入、dsv_core 纯净性、核心链静默 except、Ruff 规则）
.\.venv\Scripts\python.exe -X utf8 scripts\static_gate.py
```

### 4.3 离线测试与 QA 验证（需当前任务明确授权）

```powershell
# 按 Profile 运行离线测试（Unit / Quick / Trading / Runtime / FullOffline / SmokeE2E / TradingE2E / DesktopE2E / FaultE2E / StatefulE2E / SimAll / ReleaseGate）
.\scripts\test.ps1 -Profile Quick
.\scripts\test.ps1 -Profile ReleaseGate

# 运行全量 unittest
$env:PYTHONPATH = 'src'
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -v

# 完整架构与规格哈希守卫（含 static_gate + spec SHA-256 核验）
.\.venv\Scripts\python.exe -X utf8 qa\check.py

# 新增/重命名/删除 unittest 后同步测试注册表
.\.venv\Scripts\python.exe -X utf8 qa\test_registry.py --refresh
.\.venv\Scripts\python.exe -X utf8 qa\test_registry.py
```

---

## 5. 打包、发布与 `.local/` 凭据交接清单

### 5.1 交付物与构建脚本

| 交付类型 | 构建命令 | 关键注意事项 |
| --- | --- | --- |
| **首次/全量私有交付包** | `scripts/build-portable.ps1 -DeliveryMode RuntimeConfigured -DeliveryConfigDirectory <dir>` | 必须带齐 `runtime.json`、`OnlineTrader-defaults.json`、`OnlineTrader-parameters.json`（保持 `no_open_after_open: false`）、启用 `private/diagnostics-upload.json` 及更新源参数。 |
| **测试用临时实包** | `scripts/build-test-portable.ps1` | 产出显式标记 `TEST-ONLY` 的目录，不生成发布 ZIP。 |
| **受管更新载荷** | `scripts/build-update-payload.ps1` | 仅含程序本体 + `update-payload.json`（`standalone: false`），**严禁**包含 `runtime/`、`OnlineTrader-*.json`、`algo-execution.json`、`update-source.json`、`active.json`、`OnlineTrader.ini`。 |
| **可选算法出包开关** | 上述脚本追加 `-IncludeAlgoExecution` | 默认**排除** `optional/algo_execution/`，仅显式传参时打入。 |
| **极狐 / GitLab 发布** | `scripts/publish_gitlab_update.py` | 默认 dry-run 校验归档与 SHA-256，确认授权后加 `--publish`。 |

### 5.2 本机私有凭据目录（`.local/`，已 `.gitignore`）

发版机或开发机上的本地私有凭据统一存放于仓库根目录 `.local/`（**严禁提交 Git、严禁打印明文、严禁整体打入制品**），接手时请向原维护者通过私有安全渠道核对交接以下文件：
- `.local/jihulab-release.json` / `.local/jihulab-release.token`：极狐 Release 发布配置与写令牌
- `.local/jihulab-read.token`：写入客户 `update-source.json` 的只读自动更新令牌（严禁写权限令牌）
- `.local/jihulab-owner.token`：项目级管理/诊断上传配置令牌（视需要）
- `.local/sim-futures-accounts.txt`：本地模拟期货测试账号清单（TqKq / SimNow）

### 5.3 发版特殊业务规则

- **打包前测试确认**：每次获准打包前必须先确认是否运行全量测试；若跳过测试，交付说明必须明确标明**未测试**并列出省略项。
- **白银合约规则**：正式交付物允许随包配置白银（含白银主连及上期所 `ag` 具体合约月），不得仅因存在白银配置而停止交付，也不得未经确认擅自增删或替换。

---

## 6. 演进现状与后续待办路线图

### 已落地模块
- Standalone Trading Runtime 完整执行链、Plan B 启动推算与全账户收敛
- 统一订单风险核算（`order_risk.py`）与优先级执行规划（`execution_planner.py`）
- 单活线程异步核对探测、正向存在性持久化与 Scheme A 跨交易日受限人工恢复
- Trading Workbench 组件化拆分（`desktop/workbench_ui/`）与 UI 卡顿监控
- 可选只读 CTP 双行情源 P0–P2（独立子进程、对称延迟/价差对比、有界录制、`MarketFeedMonitorPanel`）
- 可选算法执行 Phase 0–2（`DIRECT` + `TWAP`、`Adaptive` 定价、Workbench 面板、指标、默认排除出包）
- 录盘行情回放与场景引擎（`qa/scenario_engine/`、`MARKET_REPLAY_FIXTURE/1`）

### 待实施 / 未开放项
1. **双行情源 P3 主源切换（`DUAL_SELECTED`）**：当前配置解析已预留字段，但运行时仍强制天勤权威；需先基于 P2 实盘/模拟对照数据完成独立验收后，再开放主源选择与受控故障转移（参见 [dual-market-feed-ctp-tq-20261129.md](proposals/dual-market-feed-ctp-tq-20261129.md)）。
2. **可选算法 `VWAP` / `POV`**：当前仅 `DIRECT` / `TWAP` 生效，`VWAP` / `POV` 被校验拒绝（参见 [optional-algorithmic-execution.md](plans/optional-algorithmic-execution.md)）。
3. **多合约上限差异（已知现状）**：UI 手动新增弹窗 `SymbolEditorDialog.MAX_RUNTIME_SYMBOLS = 11`，而批量导入（`symbol_xlsx.py` / `symbol_csv.py`）、`DsvProfile` 与 `startup_metadata.py` 支持最多 `64` 个合约（详见 [workbench.md](workbench.md) §5）。

---

## 7. 高频排障速查

| 现象 / 错误码 | 原因与排查方向 |
| --- | --- |
| 启动后未自动下单 | Standalone 默认以 `DISARMED` 启动（仅同步事实与 Plan B 预览），需用户在 Workbench 显式点击启动策略（`ARMED`）。 |
| `E_STARTUP_METADATA` / 启动失败 | 查看 `<runtime-root>/diagnostics/startup-failure.json`，通常为配置中存在过期合约、非 `FUTURE` 合约或合约元数据查询失败。 |
| `CROSS_DAY_MANUAL_REVIEW_REQUIRED` | 存在上一交易日未结异常委托，系统禁止常规自动核对或普通 `RECONCILE` 释放，需在异常委托页按 Scheme A 条件执行跨日受限人工处置（处置会全局停开新仓）。 |
| `RECONCILE_PROBE_TIMED_OUT_WAITING_EXIT` | 后台单活线程探测超时且旧线程尚未退出，正常合约不受影响，异常合约保持隔离，待旧线程退出后自动恢复可探测状态。 |
| `EXTERNAL_ORDER_PRICE_CONFLICT` | 存在可能与保护平仓/分离减仓价格对敲的反向外部挂单，系统阻断发单防止自成交，需人工撤除对应外部挂单。 |
| 界面提示 `STALE` vs `QUOTE_AGE` | `STALE` 是 Workbench 与 Runtime 投影未及时刷新（降风险操作仍可经 Owner 复核放行）；`QUOTE_AGE` / `FEED_HEALTH_BLOCK` 是 Owner 侧行情超龄或断流（仅门禁新开仓，不阻断保护平仓与撤单）。 |
| 界面疑似卡死 | 检查 `<runtime-root>/diagnostics/ui-hang-diagnostics.jsonl` 与 `ui-hang-faulthandler.log`（`UiHangMonitor` 5 秒阈值自动异步抓取全线程堆栈）。 |
| 界面表格刷新时左右抖动 | 遵守 [workbench.md](workbench.md) §5 布局稳定性约束：`symbol_grid` 禁止在高频更新列混用 `ResizeToContents` 与 `Stretch`，动态状态 `QLabel` 使用 `QSizePolicy.Ignored`。 |

---

## 8. 文档与 AI Skill 速查索引

- **开发与安全总纲**：[AGENTS.md](../AGENTS.md)、[README.md](../README.md)
- **核心专项文档**：
  - [architecture.md](architecture.md)（架构与模块边界）
  - [runtime.md](runtime.md)（运行时、订单风险、收敛、行情健康、维护停机与可选算法合同）
  - [strategy.md](strategy.md)（DSV 策略规则与已批准行为差异）
  - [workbench.md](workbench.md)（组件化工作台交互、参数与报表）
  - [storage.md](storage.md)（数据权威、临时 Journal 与 WAL 缓存）
  - [testing.md](testing.md)（静态门禁、离线 Profile 与场景引擎）
  - [delivery.md](delivery.md)（打包规范、随包配置与极狐更新）
  - [diagnostics.md](diagnostics.md)（诊断事件、盘后上报与排障）
- **项目内 AI Skills**（位于 `.agents/skills/`）：
  - [standalone-runtime-dev](../.agents/skills/standalone-runtime-dev/SKILL.md)：Standalone Runtime、统一订单规划、核对探测与跨日恢复、合约标识、双行情源与维护生命周期开发
  - [workbench-ui-dev](../.agents/skills/workbench-ui-dev/SKILL.md)：PySide6 组件化工作台 UI、主线程边界、布局防抖动、`CommandBus`、参数草稿与只读报表开发
  - [trading-change-review](../.agents/skills/trading-change-review/SKILL.md)：交易链变更的历史感知代码审核、实盘安全不变量核对与审校意见甄别
  - [live-trading-diagnostics](../.agents/skills/live-trading-diagnostics/SKILL.md)：实盘/模拟盘与桌面端故障只读诊断、`UiHangMonitor`/启动失败/错误码根因溯源
  - [offline-qa-and-invariants](../.agents/skills/offline-qa-and-invariants/SKILL.md)：离线测试授权门禁、`test.ps1` Profile 选型、执行不变量与假行情/录盘场景测试
  - [dsv-parity-review](../.agents/skills/dsv-parity-review/SKILL.md)：DSV 策略一致性、Replacement candidate 与录盘回放核对
  - [algo-execution-dev](../.agents/skills/algo-execution-dev/SKILL.md)：可选算法执行模块（`optional/algo_execution`、Adaptive、TWAP）
  - [release-and-delivery](../.agents/skills/release-and-delivery/SKILL.md)：便携包、`TEST-ONLY`、更新载荷构建与极狐发布
