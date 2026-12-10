# OnlineTrader 减法裁决与实施清单

> 基线：main `bab61b9300f7bd619aa77468e34885c7ad650461`（2026-12-10）
> 本文件替代原 `docs/subtraction-review/` 八份文档。只记录裁决、具体改动和验收，不建立额外审批流程。

## 一、最终裁决

| 项目 | 裁决 | 下一步 |
|---|---|---|
| `StandaloneReportsWindow` | 删除重复窗口 | PR 1；保留 Workbench 现有历史/权益/日报能力和 `EquityChart` |
| `qa/test_manifest.json` | 删除逐测试方法 ID 和无用标签 | PR 2；AST 自动发现，Manifest 只留模块执行策略 |
| Journal 文件 SQLite | 暂不改 | 直接沿用 `docs/plans/second-round-subtraction/PR-6-journal-memory-evaluation.md`；没有明确收益不改 |
| 启动只读 TqApi | 暂不合并 | 评估点是 `runtime/startup_metadata.py:67` 的 `ReadOnlyApi(TqApi)`，对照交易连接 `gateway/simnow.py:98`、`gateway/tqkq.py:113`；没有可重复的启动耗时收益就不动 |
| 算法执行 | 去留待核实，不再默认“冻结保留” | 查最近连续 90 天真实模拟/实盘算法执行记录、账户覆盖和实际使用人；只有真实使用或明确客户承诺才保留 |
| CTP 只读行情对照 | 去留待核实，不再默认“旁路所以保留” | 查最近 90 天面板打开/对照查看记录及实际排障案例；没有使用证据则移除对照 UI 和连接负担，TQ 权威行情不变 |
| 诊断自动上传、独立离线分析 | 去留待核实 | 查最近 90 天上传次数、被支持人员实际使用次数；优先保留脱敏和本地一键打包，自动上传/独立工具没有实际使用证据则退役 |
| DSV 交易核心、Owner 写连接、TQ 权威行情、风控、订单/成交/持仓收敛、收盘强平 | 保留 | 不属于本轮减法目标，不改变业务语义 |
| 双进程/IPC、凭据、日历/授时、更新器、账户历史缓存和结算单 | 保留现状 | 只修真实 Bug，不为整洁而重构 |
| FakeBroker、OfflineRuntime、DSV Parity、DesktopE2E | 保留 | 核心交易保护网，不得因减法减少覆盖 |
| 随机场景、合成行情、Shrinker、Mutation Testing | 保留现有工具、按需运行 | 不扩张框架，不要求普通 PR 全部运行 |

**90 天使用审查规则：**以真实执行/查看/上传/支持工单为证据，不以代码存在、功能可用或测试覆盖作为使用证据。没有可核验使用证据的可选功能，不自动获得长期保留资格；先确认日志/遥测确实覆盖该行为，再作删除决定。不得虚构使用率。

**现有证据源的边界（已对照源码）：**
- 算法执行：`ALGO_PLAN_COMPLETED` 由 `EXECUTION` 诊断事件记录，只证明已完成的算法计划；没有独立的面板打开/启用事件，零条记录不能单独证明无人使用。
- CTP 对照：`MD_SOURCE_STATE_CHANGED` / `MD_COMPARE_SUMMARY` 由 `MARKET_DATA` 诊断事件记录；面板没有打开次数埋点，且 `MARKET_DATA` 不在 Reporter 的关键事件保留组件中，不完整的上传包不能用来证明零使用。优先核对原始本地事件段和双行情录制。
- 诊断上传：本地 `upload-results.ndjson` 记录结果；上传配置不存在时 Reporter 返回 `LOCAL_ONLY`，自动上传不是默认开启。离线分析工具的使用没有代码埋点，需要查支持工单/工程师记录。

## 二、PR 1：删除 StandaloneReportsWindow

**目标：**删除重复独立窗口及其生命周期；不重写报表引擎，不把旧窗口的所有表格迁移成另一套 UI。

修改范围：

- `src/online_trader/desktop/reports.py`：删除 `_STANDALONE_TABS`、`_StandaloneExportTask`、`StandaloneReportsWindow` 及窗口专属 imports；**保留 `EquityChart`**。
- `src/online_trader/desktop/workbench_shell/session_tools.py`：移除独立窗口创建/刷新/显示/账户切换关闭；“报表”入口改为定位到 Workbench 已有“对账与报表”页，非 Runtime 旧入口保持原行为。
- `src/online_trader/desktop/workbench_shell/runtime_bridge.py`、`workbench.py`、`workbench_shell/host.py`、`workbench_shell/maintenance.py`：移除仅服务于子窗口的刷新回调、`_reports_window` 状态和关闭清理。
- `src/online_trader/desktop/workbench_layout.py`、`workbench_ui/equity.py`：移除打开重复窗口的按钮/刷新调用；保留现有权益曲线、账号历史、日报导出和历史表格。
- `tests/test_standalone_report.py`：只删除 `StandaloneReportsWindowCacheTests` 和窗口类 import；保留报表数据构建、切片、缓存、成交/资金计算测试。

保留：`EquityChart`、`AccountHistoryPanel.standalone_report_data()`、现有历史数据缓存/同步、`runtime/export.py` 的数据构建和导出函数、现有日报导出。不要顺手删除 CSV/XLSX/JSON 导出格式，也不要重写历史数据模型。

验收：全仓不再引用 `StandaloneReportsWindow` 或 `_reports_window`；Workbench 现有“账号成交历史”“对账与报表”、权益曲线、日报导出可用；相关测试通过；不改 Owner/交易链路。

## 三、PR 2：简化测试注册

**目标：**不再在 Manifest 重复保存每个测试方法 ID；AST 每次扫描 `tests/test*.py` 并直接生成实际执行 ID。

Manifest 只保存模块级 `profiles`，以及少量无法从源码可靠推导的平台例外；`Unit` 作为显式 profile，原样承接现有 `tier=T1` 的模块选择。测试 ID、依赖和单用例平台例外由 AST 从测试源码发现，不再重复存入 Manifest。Runner 固定为离线执行。

删除：逐方法 `cases` 清单、`risk/UNTRIAGED`、`domains`、`legacy`、未被执行的 `timeout_seconds`、83 个默认 `platform` 值、逐模块 `broker_mode`、重复存储的 `requirements` 和 `case_overrides`；保留 5 个确实影响执行选择的 Windows 模块限制。不得把未执行的 timeout 元数据误称为超时保护。

Runner：`FullOffline` 和 `ReleaseGate` 从 AST 发现结果构造全部离线测试；`Affected` 在依赖映射未验证前继续回退 FullOffline；Quick/Trading/Runtime/Unit 仍按模块 profile 选择。E2E 场景清单不变。

验收：对比改造前后 `qa/test_runner.py --profile FullOffline --list-only --show-ids` 和 `--profile ReleaseGate --list-only --show-ids` 的完整 unittest ID 集合及 E2E 场景集合；必须完全一致（新增测试另行计入），不能只比较数量。新增测试方法自动纳入 FullOffline/ReleaseGate；重复/无法静态发现的测试仍明确报错。

## 四、共同边界

- 一个 PR 只处理一个工作包；不顺手重构无关模块。
- 不改变交易策略、订单、成交、持仓、风控、跨交易日或收盘强平语义。
- 不以减少代码行数替代功能和测试验收。
- 代码改动必须有可复现测试结果；不能运行的测试要明确说明，不能写成通过。
- 冻结或候选退役功能仍允许必要 Bug/安全修复；正式删除前必须核实实际用户使用和外部依赖。
