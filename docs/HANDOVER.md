# OnlineTrader 项目交接与快速上手

> [!NOTE]
> 本文档汇总项目基线、日常开发入口、`.local/` 凭据交接清单、当前未完成演进路线与高频排障要点。架构拓扑与完整模块边界见 [architecture.md](architecture.md)，核心交易红线见 [AGENTS.md](../AGENTS.md) §3，专项合同见第 6 节文档索引。

---

## 1. 项目基线与技术栈

- **产品定位**：独立 Windows 期货交易桌面软件，默认以 **Standalone Trading Runtime** 作为运行与交付路径（执行器与界面进程解耦，期货账户为唯一持仓/资金/委托/成交权威）。
- **版本与源码身份**：统一以 [pyproject.toml](../pyproject.toml)、[\_\_init\_\_.py](../src/online_trader/__init__.py)、`git rev-parse HEAD` 及制品构建清单（`base-build-manifest.json` / `update-payload.json`）为准；运行期可在 Workbench「关于 OnlineTrader」与诊断包中查看精确构建身份（`build_identity.py`）。
- **主分支**：`main`
- **锁定依赖**：
  - Python `>=3.13,<3.14`（见 `.python-version`）
  - 桌面端：`PySide6==6.8.2.1`；行情/交易适配：`tqsdk==3.10.5`
  - 可选只读 CTP 依赖：`openctp-ctp==6.7.11.0`（`[project.optional-dependencies] ctp-md`，同时服务只读行情子进程 `--ctp-md-worker` 与 SimNow 历史结算单子进程 `--ctp-settlement-worker`）
  - 校验与静态门禁：`jsonschema==4.26.0`、`referencing==0.37.0`、Ruff（锁定于 [requirements-dev.lock](../requirements-dev.lock)）
  - 测试规模：以 [qa/test_manifest.json](../qa/test_manifest.json) 与 [qa/test_runner.py](../qa/test_runner.py) 为准（不在此硬编码易漂移数字）

---

## 2. 日常开发速查

```powershell
# 启动源码开发态工作台（自动选取桌面最新 *-Runtime-Configured/runtime）
.\scripts\start-dev-runtime-workbench.ps1

# 或显式指定 runtime 目录
.\.venv\Scripts\python.exe -m online_trader.desktop.entrypoint --runtime-root <目录>

# 日常必跑静态检查（不连柜台、不运行测试、不自动改码）
.\.venv\Scripts\python.exe -X utf8 -m compileall -q src tests qa
.\.venv\Scripts\python.exe -X utf8 scripts\static_gate.py
```

授权测试命令（`scripts/test.ps1`、`qa/check.py`、`qa/test_registry.py`）见 [testing.md](testing.md)；打包与发布命令见 [delivery.md](delivery.md)。

---

## 3. 本机私有凭据交接清单（`.local/`）

开发机或发版机的私有凭据统一存放于仓库根目录已 `.gitignore` 的 `.local/`（**严禁提交 Git、严禁打印明文、严禁打入交付制品**），交接时通过私有安全渠道核对：
- `.local/jihulab-release.json` / `.local/jihulab-release.token`：极狐 Release 发布配置与写令牌
- `.local/jihulab-read.token`：写入客户 `update-source.json` 的只读自动更新令牌（严禁写权限令牌）
- `.local/jihulab-owner.token`：项目级管理/诊断上传配置令牌（视需要）
- `.local/sim-futures-accounts.txt`：本地模拟期货测试账号清单（TqKq / SimNow）

发版前必须向用户确认是否执行全量测试，且正式交付遵循 [delivery.md](delivery.md) 中的随包配置、安全扫描与白银合约规则。

---

## 4. 演进现状与开放路线图

### 已落地核心能力
- **Standalone Trading Runtime（唯一生产路径，已完成全局减法治理）**：已退役 Legacy Kernel / Replacement 双轨生产代码；单 Owner/单 Sender/临时 Journal、`NOT_STARTED / TRADING / USER_STOPPED / MAINTENANCE` 最小权限模型（冷启动与跨日换日零自动交易）、统一 `_plan_side_close()` 收敛与平仓循环、4 层订单模型与 8 秒短超时 `local_ttl_expiry` 防重及迟到重绑、本机人工 vs 非人工二元归属、统一账户级持仓快照与非配置合约推断盘段、有界控制面调度（`25ms`/`15ms`）与异步热增合约、Named Pipe `_PipeHandleOwner` 与 Win32 进程身份校验。
- **账户历史与本机来源**：`ManualOrderOrigins`（MachineGuid 摘要 SQLite）、单并发 `AccountHistorySyncWorker` + `--ctp-settlement-worker` SimNow 近 5 日结算单同步、`account-history.db` WAL 一致性只读导出与统一 `CredentialProvider`。
- **桌面工作台组件化与壳层重构**：`desktop/workbench_shell/` + `desktop/workbench_ui/`（含后台日志/导出 Worker、纯视图状态、布局防抖动与 `UiHangMonitor`）。
- **可选扩展模块**：只读 CTP 双行情源 P0–P2（`TQ_ONLY`/`DUAL_OBSERVE`、有界录制、`MarketFeedMonitorPanel`）；可选算法执行 Phase 0–2（`DIRECT`/`TWAP`、`Adaptive` 定价、`AlgoExecutionPanel`、默认排除出包）。
- **离线 QA 与交付安全**：录盘回放场景引擎（`qa/scenario_engine/`）、性能基线（`qa/perf_baseline.py` / `qa/view_perf_baseline.py`）、差分框架（`qa/diff_harness.py`）与交付包安全扫描（`scan_bundle_security()`）。

### 待实施 / 未开放项
1. **双行情源 P3/P4**：主源切换（`DUAL_SELECTED`）与受控自动故障转移尚未开放（仍强制天勤权威），需先基于 P2 对照数据独立验收；详见 [dual-market-feed-ctp-tq-20261129.md](proposals/dual-market-feed-ctp-tq-20261129.md)。
2. **可选算法 `VWAP` / `POV`**：接口已预留但校验拒绝，需在成交量数据覆盖验收后推进，并补齐模拟账户端到端签收；详见 [optional-algorithmic-execution.md](plans/optional-algorithmic-execution.md)。
3. **账户历史同步 UI 触发**：后端 `AccountHistorySyncWorker` 已实现 `request_range_sync()` / `request_full_sync()`，工作台 `AccountHistoryPanel` 当前仅展示同步状态与启动近 5 日自动同步，手动区间/全量回溯按钮尚未接入 IPC/UI。
4. **中期架构治理余项**：
   - 控制面全异步 Command Ledger（解除 `WorkbenchEndpoint` 对临时 `ledger.db` 的只读查询，将非热增命令进一步异步化）；
   - 交付数字签名、版本升级配置兼容性自动预检与属性/变异测试扩展。

---

## 5. 高频排障速查

| 现象 / 错误码 | 原因与排查方向 |
| --- | --- |
| 启动后未自动下单 | Standalone 默认以 `NOT_STARTED`（`DISARMED`）启动（同步事实与 Plan B 预览，零自动开平撤），需在 Workbench 显式点击启动策略（`TRADING`/`ARMED`）。 |
| `E_STARTUP_METADATA` / 启动失败 | 查看 `<runtime-root>/diagnostics/startup-failure.json`，通常为配置存在过期合约、非 `FUTURE` 合约或合约元数据查询失败。 |
| 本机未确认子单短暂占量 | Standalone 对 `UNKNOWN`/`CALL_RETURNED`/`SEND_POSSIBLE` 保留 8 秒防重窗口，若柜台实时快照无该委托则通过 `local_ttl_expiry` 自动释放（含 60 秒开仓冷却与 8 秒人工仓保护），迟到回报到达时允许自动重绑。 |
| 跨交易日有残余持仓或旧未结子单 | Standalone 换日 `_roll_day()` 自动作废旧未结子单（`CROSS_DAY_ORDER_AUTO_EXPIRED`）并重置为 `NOT_STARTED`（零自动平仓/撤单）；待用户点击启动策略后由统一收敛一并清理隔夜昨仓与非策略挂单。 |
| 界面提示 `STALE` vs `QUOTE_AGE` | `STALE` 是 Workbench 与 Runtime 投影未及时刷新（降风险操作仍经 `OWNER_RECHECK_OPERATIONS` 放行，含手动平仓与撤单）；`QUOTE_AGE` / `FEED_HEALTH_BLOCK` 是 Owner 侧行情超龄或断流（仅门禁新开仓，不阻断保护平仓与撤单）。 |
| 账号历史显示 `UNAVAILABLE` | `TQKQ` 快期模拟无跨日结算单接口，诚实标记 `UNAVAILABLE`；SimNow 历史回溯失败请检查 `openctp-ctp` 与 `--ctp-settlement-worker` 诊断日志。 |
| 界面疑似卡死 | 检查 `<runtime-root>/diagnostics/ui-hang-diagnostics.jsonl` 与 `ui-hang-faulthandler.log`（`UiHangMonitor` 5 秒阈值自动抓取全线程堆栈）。 |
| 界面表格刷新时左右抖动 | 遵守 [workbench.md](workbench.md) §5 布局防抖动约束：`symbol_grid` 禁止在高频更新列混用 `ResizeToContents` 与 `Stretch`，动态 `QLabel` 使用 `QSizePolicy.Ignored`。 |

---

## 6. 文档与 AI Skill 导航

- **开发与安全总纲**：[AGENTS.md](../AGENTS.md)、[README.md](../README.md)
- **核心专项文档**：
  - [architecture.md](architecture.md)（架构分层、执行路径与模块边界）
  - [runtime.md](runtime.md)（运行时、订单风险、收敛、行情健康、维护停机、可选算法与对照路径差异）
  - [strategy.md](strategy.md)（DSV 策略规则 B01–B20 与已批准行为差异）
  - [workbench.md](workbench.md)（工作台壳层与组件、CommandBus、参数、监控与报表）
  - [storage.md](storage.md)（数据权威、临时 Journal、本机来源库、WAL 历史缓存与凭证）
  - [testing.md](testing.md)（静态门禁、离线 Profile、场景引擎与验收规范）
  - [delivery.md](delivery.md)（打包、安全扫描、受管更新与极狐发布）
  - [diagnostics.md](diagnostics.md)（旁路诊断事件、盘后上报与排障链路）
- **项目内 AI Skills**（`.agents/skills/`）：
  - [standalone-runtime-dev](../.agents/skills/standalone-runtime-dev/SKILL.md) / [workbench-ui-dev](../.agents/skills/workbench-ui-dev/SKILL.md) / [trading-change-review](../.agents/skills/trading-change-review/SKILL.md) / [live-trading-diagnostics](../.agents/skills/live-trading-diagnostics/SKILL.md) / [offline-qa-and-invariants](../.agents/skills/offline-qa-and-invariants/SKILL.md) / [dsv-parity-review](../.agents/skills/dsv-parity-review/SKILL.md) / [algo-execution-dev](../.agents/skills/algo-execution-dev/SKILL.md) / [release-and-delivery](../.agents/skills/release-and-delivery/SKILL.md)
