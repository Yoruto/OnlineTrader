# 测试与验收方法

## 1. 日常开发检查（默认唯一允许）

日常修改源码后，默认**仅运行字节码编译检查**（必要时可运行只读静态门禁，不连柜台、不运行测试、不自动修改源码；除非当前任务已获明确测试授权）：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m compileall -q src tests qa
.\.venv\Scripts\python.exe -X utf8 scripts\static_gate.py
```

---

## 2. 离线仿真与回归 Profile

在获得明确测试授权后，可通过 [scripts/test.ps1](../scripts/test.ps1) 或 [qa/test_runner.py](../qa/test_runner.py) 按模块 Profile 选择离线验证集（每次运行在 `output/tests/<run_id>/evidence-index.json` 生成 `ONLINE_TRADER_EVIDENCE_BUNDLE/1` 证据索引）：

| Profile | 覆盖范围 | 说明 |
| --- | --- | --- |
| `Unit` | 显式标记为 `Unit` 的模块单测 | 模块选择保持既有集合；具体平台/依赖由 AST 预检判断 |
| `Quick` / `Trading` / `Runtime` / `FullOffline` | 按模块 Profile 选择离线 `unittest` 集合；`FullOffline` 自动包含全部 AST 发现用例 | `Affected` 当前因路径映射未核验而 fail-closed 退回 `FullOffline` |
| `SmokeE2E` / `TradingE2E` / `TradingExtended` | 独立 QA Owner 子进程 + `FakeBroker` + `FakeMarket` + `VirtualClock` + `ReferenceOracle` | 分别覆盖 1 / 6 / 9 个离线端到端交易链路仿真场景 |
| `DesktopE2E` | 真实 Qt 工作台面板 + Runtime/`FakeBroker`（3 个场景） | 校验 UI 操作与后端状态一致性 |
| `FaultE2E` | 断流（`QUIET`/`FEED_SUSPECTED_STALLED`）、重连同步、SDK 泵阻塞、命令幂等/冲突（5 个场景） | 故障注入与诊断 JSONL 核验 |
| `StatefulE2E` | 确定性种子状态机探索、轨迹回放与 Oracle 负向控制（2 个场景） | 标准库实现，无三方依赖 |
| `SimAll` | 全部无头 Fake 行情/持仓仿真（17 个场景） | 涵盖 `TradingE2E`、时钟/恢复、`FaultE2E`、`timeline_001`、`StatefulE2E` |
| `ReleaseGate` | `FullOffline` 单测 + 独立子进程运行 20 个去重 E2E 场景（`SimAll` 17 + `params_001` + `desktop_001` + `desktop_002`） | 离线全量门禁，不打包、不连真实账户 |
| `LivePreflight` | 默认 fail-closed 返回 `NOT_RUN` | 仅显式传 `--authorize-live` / `-AuthorizeLive` 时对 4 个在线核对脚本做静态 AST 语法检查，不连柜台 |
| `FullMarket10D` | 业务领域场景及同一模拟账户上的十日录盘连续性 | 独立于 `ReleaseGate` 的候选检查。实际覆盖见[客户闭环验收映射](../qa/scenarios/fullmarket/README.md#客户闭环改造) |

支持 `--list-only` / `-ListOnly`、`--show-ids` / `-ShowIds`、`--base-ref` / `-BaseRef` 与 `--authorize-live` / `-AuthorizeLive` 参数。完整源码回归命令（需授权）：

```powershell
$env:PYTHONPATH = 'src'
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -v
```

---

## 3. 录盘回放、基线工具与核心不变量测试映射

- **录盘只读 Fixture（`MARKET_REPLAY_FIXTURE/1`）**：位于 `qa/fixtures/market/recorded/<YYYY-MM-DD>/`（不含凭据、委托或账本），使用 [qa/market_data/import_recording.py](../qa/market_data/import_recording.py) 生成 `market_fixture.sqlite3` 与 `manifest.json`，经 [qa/market_data/validate.py](../qa/market_data/validate.py) 校验。
- **30 分钟 6 交易所确定性模拟行情**：[qa/market_data/generate_fake_30min.py](../qa/market_data/generate_fake_30min.py) 覆盖 6 家交易所及涨跌停、断流、宽点差等场景（显式局部 `random.Random(seed)`）。
- **性能与差分基线工具**：
  - [qa/perf_baseline.py](../qa/perf_baseline.py)（`ONLINE_TRADER_PERF_BASELINE/1`）：按 `1 / 11 / 32 / 64` 合约规模 × 6 类场景采集核心热路径延迟、Journal 提交、投影与内存基线；
  - [qa/view_perf_baseline.py](../qa/view_perf_baseline.py) + `tests/test_view_perf_and_invariants.py`：工作台视图刷新性能与纯视图不变量测试；
  - [qa/diff_harness.py](../qa/diff_harness.py)（`ONLINE_TRADER_DIFF_BASELINE/2`）：确定性差分对比框架。
离线场景使用无凭据 fixture，隔离 TqSdk、CTP 与发布服务的网络端点。按[运行时合同](runtime.md)核对部分及迟到成交、撤单在途占量、SHFE/INE 分桶和行情门禁；换日后的授权、旧单与迟到成交按[换日规范](day-rollover.md)判断。冻结 DSV 同输入差分走 [dsv-parity-review](../.agents/skills/dsv-parity-review/SKILL.md)。

- **核心交易与工程不变量测试映射**：
  - **Standalone 非阻塞执行、8 秒短超时自动释放与迟到重绑、换日零自动交易与新日快照核对、撤单周期恢复**：`tests/test_order_execution_invariants.py`、`tests/test_audit_reconciliation_cancel_cache.py`、`tests/test_dev46_rollover_and_pending.py`、`tests/test_runtime_fault_isolation.py`、`tests/test_maintenance_policy.py`；
  - **集合竞价 / 停盘恢复 / 涨跌停与柜台拒单退避**：`tests/test_market_permissions_and_auction.py`、`tests/test_account_convergence.py`；
  - **本机人工来源与二元归属 / 重启 `DISARMED` 恢复**：`tests/test_dev51_special_cases.py`、`tests/test_runtime_workbench.py`；
  - **架构收口、CTP 结算单历史同步与交付安全**：`tests/test_runtime_consolidation_and_history_sync.py`、`tests/test_ctp_settlement_history.py`、`tests/test_delivery_security.py`。
- **场景引擎（`qa/scenario_engine/`）**：三层真值分离（市场真值 / 通道观测 / 模拟撮合），支持确定性录盘回放（`runner.py`、`replay_source.py`）、离线生产 `DsvSdkAdapter` 桥接（`sdk_bridge.py`）、通道与撮合故障注入（`channel.py`、`matcher.py`）、合成行情（`segment_index.py`、`synthesizer.py`、`random_gen.py`）、最小失败缩减（`shrinker.py`）、实墙钟与 UI 压测（`stress_runner.py`、`monitor.py`、`ui_stress.py`）及跨多日耐久回放（`multiday.py`）。

---

## 4. 测试注册表与静态架构守卫

- `qa/test_registry.py` 使用 AST 发现 `tests/test*.py` 中的测试方法 ID，方法新增、重命名或删除无需修改 Manifest。Manifest 只保存模块级 Profile 和少量平台例外。`FullOffline`、`ReleaseGate` 和当前回退到全量的 `Affected` 自动包含新模块。新增或删除模块时运行 `qa/test_registry.py --refresh`，核对分组与平台限制，再运行 `qa/test_registry.py`。未登记的模块不会进入 `Unit`、`Quick`、`Trading` 或 `Runtime`。
- [scripts/static_gate.py](../scripts/static_gate.py) 为只读静态检查唯一规则来源，涵盖字节码编译、禁止导入边界（禁用 `v7_trader`/`vnpy`/`wt9_v7`/`pickle`/`qa`/`tests`、受控白名单外的 `tqsdk`、核心对 `optional`/`online_trader_algo_execution` 的静态导入，以及 `WORKBENCH_SHELL_MODULES` 禁止 `workbench_ui/*` 反向导入壳层）、`dsv_core` 纯净性、Standalone 核心链异常吞噬检查及只读 `ruff check --no-fix`（规则见 [pyproject.toml](../pyproject.toml)，工具版本锁定于 [requirements-dev.lock](../requirements-dev.lock)）。
- [qa/check.py](../qa/check.py) 复用 `scripts/static_gate.py` 并强制要求 `ruff` 可用，同时核验 [spec-source.json](spec-source.json) / `docs/spec-extension-*.json` 与 `src/online_trader/resources/` 之间的 SHA-256 一致性及完整离线 `unittest` 证据。注：[docs/dependencies.json](dependencies.json) 为第三方包版本与许可证清单，不参与 `qa/check.py` 架构规则校验。

---

## 5. 独立验收与报告规范

- [业务缺陷检出审计](../qa/mutation/README.md)复用现有离线 Profile。先验同一候选基线，后在隔离副本注入业务变体。独立核对检出和漏检后计算检出率，单列环境问题和无效变体。

- 根据 [dev53 在线全量验收方案](plans/dev53-online-full-acceptance.md)，使用 [独立在线验收入口](../qa/online/README.md)计划实际 Workbench 与获准模拟柜台验收、登记独立证据并生成覆盖报告。在线连接、报撤单、故障及制品操作须符合本次授权。

- 授权验收由未参与该版本实现的测试 Agent 使用 `independent-testing` 执行。先根据用户流程、公开合同或冻结参考记录预期，再从实际入口核对结果。全量测试先汇总同一版本的缺陷及未测项，再安排修复与复测。
- **范围隔离**：离线仿真、连接模拟盘（TqKq/SimNow）、Windows 实包验收必须分别报告，**严禁将离线通过混写为真实柜台或最终制品通过**。
- **验收声明要素**：每项验收结论必须绑定完整候选 Git `SHA`、实际运行入口与场景/fixture、运行环境，以及分列的 `PASS / FAIL / SKIP / NOT_RUN` 计数；未取得原件的本地报告只能记为 `REPORTED`，不可当作本次独立核验结论。
