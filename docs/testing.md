# 测试与验收方法

## 1. 日常开发检查（默认唯一允许）

日常修改源码后，默认**仅运行字节码编译检查**（必要时可运行只读静态门禁，不连柜台、不运行测试、不自动修改源码；除非当前任务已获明确测试授权）：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m compileall -q src tests qa
.\.venv\Scripts\python.exe -X utf8 scripts\static_gate.py
```

---

## 2. 离线仿真与回归 Profile

在获得明确测试授权后，可通过 [scripts/test.ps1](../scripts/test.ps1) 或 [qa/test_runner.py](../qa/test_runner.py) 按风险选择离线验证集（每次运行在 `output/tests/<run_id>/evidence-index.json` 生成 `ONLINE_TRADER_EVIDENCE_BUNDLE/1` 证据索引）：

| Profile | 覆盖范围 | 说明 |
| --- | --- | --- |
| `Unit` | 全部 `T1` 纯逻辑与合同单测 | 无工作台、无子进程、零 PySide6 依赖 |
| `Quick` / `Trading` / `Runtime` / `FullOffline` | 按风险分层的离线 `unittest` 集合 | `Affected` 当前因路径映射未核验而 fail-closed 退回 `FullOffline` |
| `SmokeE2E` / `TradingE2E` / `TradingExtended` | 独立 QA Owner 子进程 + `FakeBroker` + `FakeMarket` + `VirtualClock` + `ReferenceOracle` | 分别覆盖 1 / 6 / 9 个离线端到端交易链路仿真场景 |
| `DesktopE2E` | 真实 Qt 工作台面板 + Runtime/`FakeBroker`（3 个场景） | 校验 UI 操作与后端状态一致性 |
| `FaultE2E` | 断流（`QUIET`/`FEED_SUSPECTED_STALLED`）、重连同步、SDK 泵阻塞、命令幂等/冲突（5 个场景） | 故障注入与诊断 JSONL 核验 |
| `StatefulE2E` | 确定性种子状态机探索、轨迹回放与 Oracle 负向控制（2 个场景） | 标准库实现，无三方依赖 |
| `SimAll` | 全部无头 Fake 行情/持仓仿真（17 个场景） | 涵盖 `TradingE2E`、时钟/恢复、`FaultE2E`、`timeline_001`、`StatefulE2E` |
| `ReleaseGate` | `FullOffline` 单测 + 独立子进程运行 19 个去重 E2E 场景（`SimAll` + `TradingExtended` + `DesktopE2E`） | 离线全量门禁，不打包、不连真实账户 |
| `LivePreflight` | 默认 fail-closed 返回 `NOT_RUN` | 仅显式传 `--authorize-live` / `-AuthorizeLive` 时对 4 个在线核对脚本做静态 AST 语法检查，不连柜台 |

支持 `--list-only` / `-ListOnly`、`--show-ids` / `-ShowIds`、`--base-ref` / `-BaseRef` 与 `--authorize-live` / `-AuthorizeLive` 参数。完整源码回归命令（需授权）：

```powershell
$env:PYTHONPATH = 'src'
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -v
```

---

## 3. 录盘行情回放与场景引擎（Scenario Engine）

- **录盘只读 Fixture（`MARKET_REPLAY_FIXTURE/1`）**：位于 `qa/fixtures/market/recorded/<YYYY-MM-DD>/`（不含凭据、委托或账本），使用 [qa/market_data/import_recording.py](../qa/market_data/import_recording.py) 从录盘 JSONL 导入生成 `market_fixture.sqlite3` 与 `manifest.json`，并通过 [qa/market_data/validate.py](../qa/market_data/validate.py) 校验完整性。
- **30 分钟 6 交易所确定性模拟行情**：[qa/market_data/generate_fake_30min.py](../qa/market_data/generate_fake_30min.py) 生成覆盖上期、大商、郑商、中金、能源中心、广期 6 家交易所及涨跌停、断流、宽点差等特殊行情的确定性 Fixture（所有 `qa/` 随机源均使用显式局部 `random.Random(seed)`）。
- **离线性能基线采集（`ONLINE_TRADER_PERF_BASELINE/1`）**：[qa/perf_baseline.py](../qa/perf_baseline.py) 按 `1 / 11 / 32 / 64` 合约规模 × `steady / volatile / dense_fills / market_gap / reconnect_sync / long_run` 场景矩阵采集核心热路径延迟、临时 Journal 提交、投影构建、队列积压与内存变化基线。
- **核心交易安全不变量与测试映射**：
  - 报单未知占量 / 撤单无回报 / 部分成交后撤单 / `sync_missing` 隔离 / 今昨仓预算 / 外部挂单对敲：`tests/test_order_execution_invariants.py`、`tests/test_dev51_special_cases.py`、`tests/test_account_convergence.py`、`tests/test_audit_round2_reconciliation_recovery.py`、`tests/test_unfilled_order_stalls.py`；
  - 集合竞价 / 停盘恢复 / 涨跌停与柜台拒单退避：`tests/test_market_permissions_and_auction.py`、`tests/test_account_convergence.py`；
  - 手工干预 / 外部持仓与重启 `DISARMED` 恢复：`tests/test_external_position_recovery.py`、`tests/test_dev51_special_cases.py`、`tests/test_audit_round2_reconciliation_recovery.py`。
- **场景引擎（`qa/scenario_engine/`）**：采用三层真值分离（市场真值 / 通道观测 / 模拟撮合），提供确定性录盘回放（`runner.py`、`replay_source.py`）、离线生产 `DsvSdkAdapter` 桥接（`sdk_bridge.py`）、通道故障与撮合故障注入（`channel.py`、`matcher.py`）、分段体制识别与合成行情（`segment_index.py`、`synthesizer.py`、`random_gen.py`）、最小失败用例缩减（`shrinker.py`）、实墙钟压力与 UI 交互压测（`stress_runner.py`、`monitor.py`、`ui_stress.py`）及跨多日耐久回放（`multiday.py`）。对应回放脚本位于 `qa/scenarios/replay/`。

---

## 4. 测试注册表与静态架构守卫

- 新增、重命名或删除 `unittest` 用例时，必须同步更新 [qa/test_manifest.json](../qa/test_manifest.json)（可运行 `.\.venv\Scripts\python.exe -X utf8 qa\test_registry.py --refresh` 增量同步用例与新增模块），并运行 `.\.venv\Scripts\python.exe -X utf8 qa\test_registry.py` 校验一致性。
- [scripts/static_gate.py](../scripts/static_gate.py) 为只读静态检查唯一规则来源，涵盖字节码编译、禁止导入边界（禁用 `v7_trader`/`vnpy`/`wt9_v7`/`pickle`/`qa`/`tests`、受控白名单外的 `tqsdk` 及核心对 `optional`/`online_trader_algo_execution` 的静态导入）、`dsv_core` 纯净性、Standalone 核心链异常吞噬检查及只读 `ruff check --no-fix`（规则见 [pyproject.toml](../pyproject.toml)，开发工具版本锁定在 [requirements-dev.lock](../requirements-dev.lock)）；传入 `--require-ruff` 时缺失 `ruff` 将 fail-closed 失败。
- [qa/check.py](../qa/check.py) 复用 [scripts/static_gate.py](../scripts/static_gate.py) 的全部静态检查并强制要求 `ruff` 可用，同时负责核验 [spec-source.json](spec-source.json) / `docs/spec-extension-*.json` 与 `src/online_trader/resources/` 之间的 SHA-256 一致性及完整离线 `unittest` 证据。注：[docs/dependencies.json](dependencies.json) 为第三方 Python 包版本与许可证清单，不参与 `qa/check.py` 架构规则校验。

---

## 5. 独立验收与报告规范

- **范围隔离**：离线仿真、连接模拟盘（TqKq/SimNow）、Windows 实包验收必须分别报告，**严禁将离线通过混写为真实柜台或最终制品通过**。
- **验收声明要素**：每项验收结论必须绑定完整候选 Git `SHA`、实际运行入口与场景/fixture、运行环境，以及分列的 `PASS / FAIL / SKIP / NOT_RUN` 计数；未取得原件的本地报告只能记为 `REPORTED`，不可当作本次独立核验结论。
