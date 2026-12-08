# OnlineTrader 测试资产审计报告

> 审计基线：`main @ 2cc66a2fd8cefc3f6f126ca8aeb06838f64b5705`（2026-12-08）
> 范围：`tests/`、`qa/test_manifest.json`、`qa/test_registry.py`、`qa/test_runner.py`、`qa/e2e/`、`qa/scenarios/`
> 本 PR：仅新增审计文档，不修改生产代码、测试代码、测试清单或删除任何测试。

## 1. 审计结论

当前测试体系不需要推倒重建。已有 FakeBroker、FakeMarket、VirtualClock、OfflineTargetRuntime、独立进程 E2E、Qt Workbench Driver、ReferenceOracle、场景回放与状态序列测试等基础设施。改造重点应是重新明确测试的业务价值、层级、风险和门禁，而不是另造一套测试框架。

本次仓库清单核对得到：

- `qa/test_manifest.json` 注册 88 个 unittest 模块、1,114 个用例。
- 风险标记统计：P0 30、P1 152、P2 8、UNTRIAGED 924。
- 测试层级统计：T1 647、T2 467。当前 T1/T2 同时混合了测试成本与测试深度，不能直接等同于 Unit/Integration。
- `qa/scenarios/` 有 25 个 Python 场景文件。
- 已有多个 E2E Profile，以及包含离线单测和 E2E 的 ReleaseGate。
- `qa/test_registry.py` 的静态 AST 注册机制有价值，应保留；但模块策略推导仍包含按模块名推测 domain/profile/tier 的规则，风险默认值为 UNTRIAGED。
- `qa/e2e/coverage-map.json` 已建立旧测试到 E2E 的映射，但其中部分映射目标是模块级而非实际路径，且替代关系不能仅凭映射存在就视为已验证。

以上数量来自 manifest 和仓库树的静态盘点，不代表已逐一阅读并验证全部 1,114 个测试的断言质量。逐用例价值判定必须在后续审计中结合测试源码、fixture、被测入口及失败断言完成，不能仅根据文件名推断删除结论。

## 2. 审计原则

1. **业务合同优先**：测试首先说明它保护哪条业务规则，而不是说明它调用了哪个内部函数。
2. **分层而非替代**：E2E 检查完整业务链路，单元测试检查局部计算和边界；二者不因主题相同就互相替代。
3. **柜台事实是交易结果的基准**：订单、成交、持仓和可平数量最终要与 FakeBroker 的事实核对。
4. **测试替身不代替生产逻辑**：FakeBroker 负责模拟柜台，不得替 Runtime 更新内部持仓或修复业务状态。
5. **先证明替代，再退役旧测试**：旧测试删除前，必须有明确替代测试，并证明替代测试能击穿旧缺陷。
6. **确定性优先**：固定种子、虚拟时钟、可控回报顺序；禁止依赖真实网络和真实柜台的离线门禁。
7. **不以覆盖率或用例数量作为质量目标**：关注真实故障能否被发现、定位和复现。

## 3. 建议的测试层级

| 层级 | 定义 | 典型对象 | 主要用途 |
|---|---|---|---|
| L0 | 静态与架构检查 | Ruff、compileall、导入边界、注册完整性 | 快速阻止结构性错误 |
| L1 | 纯逻辑测试 | 计算、策略规则、时间日历、Offset、参数校验 | 快速验证确定性规则 |
| L2 | 模块集成测试 | Adapter、Journal、Owner 组件、IPC、配置仓库 | 验证模块间真实契约 |
| L3 | 交易端到端 | 独立 Owner + FakeBroker + FakeMarket + Oracle | 验证交易生命周期 |
| L4 | 桌面端到端 | 真实 Qt Workbench + Runtime + FakeBroker | 验证用户操作与界面结果 |
| L5 | 故障注入与压力 | 状态序列、随机回报、长时间、多合约、多交易日 | 找竞态、恢复和容量问题 |

`layer`、`risk`、`profiles`、`requirements` 应分别表达测试深度、业务后果、执行门禁和环境依赖。不要再用 T1/T2 同时代表速度与深度。

## 4. 当前测试资产处理建议

### 4.1 核心交易与 Runtime：保留，优先强化

| 模块 | 当前用例 | 初步决定 | 理由 / 后续动作 |
|---|---:|---|---|
| `test_account_convergence` | 19 | 保留 | 账户目标收敛、相反方向先平后开、未知持仓隔离；补足端到端链路 |
| `test_order_execution_invariants` | 7 | 保留 | 平仓预算、撤单活性等关键不变量；审查是否应归入 trading |
| `test_unfilled_order_stalls` | 13 | 保留 | UNKNOWN、撤单迟迟无终态、隔离合约恢复等高价值故障 |
| `test_target_owner_runtime` | 38 | 保留并拆分 | 覆盖 Owner 运行、命令幂等、授权、恢复和投影；按业务合同拆分，不重写 |
| `test_runtime_workbench` | 21 | 保留并强化 | 当前主要验证 Workbench 与 CommandBus；补真实用户事件和端到端结果 |
| `test_runtime_fault_isolation` | 13 | 保留 | 故障隔离和恢复属于重要保护网 |
| `test_runtime_market_continuity` | 12 | 保留 | 行情连续性与断线恢复 |
| `test_market_permissions_and_auction` | 12 | 保留 | 市场阶段和交易权限边界 |
| `test_startup_inference` | 21 | 保留 | 启动事实推断与交易安全 |
| `test_runtime_shutdown` | 7 | 保留 | 生命周期和关闭安全 |
| `test_view_perf_and_invariants` | 26 | 保留 | UI 安全状态、渲染和响应性能 |

### 4.2 版本/修复命名模块：逐用例迁移，不直接删除

| 模块 | 用例 | 决定 |
|---|---:|---|
| `test_dev45_review_fixes` | 18 | 按订单、恢复、Runtime 业务合同迁移 |
| `test_dev46_rollover_and_pending` | 10 | 按换日、待处理委托合同迁移 |
| `test_dev51_special_cases` | 8 | 逐用例定位业务归属；无独立保护价值的才删除 |
| `test_dsv_refactor_repairs` | 26 | 检查是否已被更清晰的行为测试覆盖，不因 repairs 命名而删除 |

### 4.3 DSV 策略测试：保留业务边界，消除命名和职责重叠

重点审查模块：

- `test_dsv_entry_evidence`（31）
- `test_dsv_execution_policy`（31）
- `test_dsv_month_stop`（20）
- `test_dsv_half_pullback_parity`（19）
- `test_dsv_live_log_strict`（16）
- `test_dsv_profit_stop_config`（13）
- `test_dsv_new_requirements`（13）
- `test_dsv_profit_stop_runtime`（16）
- `test_dsv_month_stop_runtime`（16）
- `test_dsv_round_replay`（4）

建议按策略信号、入场证据、持仓保护、止盈止损、执行决策、原版 DSV 行为兼容性组织。原版日志/录盘对照测试应保留独立身份；只有确认输入、断言和覆盖行为实质重复后才合并。

### 4.4 桌面 UI 测试：保留，区分安全门禁与外观回归

- `test_runtime_workbench`、`test_view_perf_and_invariants`：核心保留。
- `test_symbol_editor`、`test_parameter_tools_desktop`：保留，归入 UI/配置功能。
- `test_symbol_editor_layout`：保留但不进入交易核心快速门禁。
- `test_workbench_tray`、`test_workbench_sounds`、`test_workbench_dingtalk`：保留为辅助功能回归，按功能影响进入相应 Profile。
- UI 错误处理必须验证从故障显示、用户操作、命令回执到恢复结果的闭环；只断言按钮存在不够。

## 5. E2E 场景资产盘点

当前 25 个场景文件，建议按下列用途维护：

| 领域 | 现有场景 |
|---|---|
| Smoke / 交易执行 | `smoke/entry_001_5lot_partial_stop_loss.py` |
| 收敛 | `convergence/convergence_001_account_target.py` |
| 委托与成交 | `cancel/cancel_001_reprice_and_late_fill.py`、`exit/exit_001_reject_recovery_and_duplicate_trade.py` |
| UNKNOWN | `unknown/unknown_001_ack_loss_and_reconcile.py`、`unknown/unknown_002_negative_reconcile.py` |
| 生命周期 / UI | `lifecycle/command_001_idempotency_and_conflict.py`、`desktop_001_workbench_lifecycle_and_trade.py`、`desktop_002_full_panel_consistency.py`、`params_001_live_save_atomicity.py` |
| 故障与恢复 | `recovery_001_crash_kill_and_restart.py`、`recovery_002_tick_error_and_crossday.py`、`fault_001` 至 `fault_004` |
| 时间 | `market_clock/clock_001_discontinuity_disarm_and_block.py`、`timeline/timeline_001_accelerated_30min_session.py` |
| 回放 / 状态序列 | `replay_001` 至 `replay_005`、`stateful_001`、`stateful_002` |

现有场景已经覆盖不少重要风险。后续优先验证它们是否真正走过生产入口、是否由柜台事实驱动、Oracle 是否独立、负向变异是否能击穿，而不是先增加大量新场景。

## 6. P0/P1 业务合同建议

第一批合同应控制数量，先覆盖真实资金与交易风险：

| 合同 ID | 业务合同 | 必须验证的结果 |
|---|---|---|
| AUTH-001 | 新启动默认无交易授权 | 未授权前不得产生实际委托 |
| AUTH-002 | 新 Boot 不继承旧授权 | 新 Owner 必须重新同步并授权 |
| POS-001 | 未知持仓不得伪装成零 | 不得依据不完整事实做错误收敛 |
| ORD-001 | 部分成交按柜台事实入账 | 成交、持仓和剩余量一致 |
| ORD-002 | UNKNOWN 不得重复报单 | 未证明原单失败前保留风险占量 |
| ORD-003 | 撤单未终态不得释放剩余量 | 迟到成交仍可正确归属 |
| ORD-004 | 成交去重 | 同一柜台成交只入账一次 |
| POS-002 | 平仓总量不得超过可平仓量 | 策略平仓与收敛共享数量预算 |
| POS-003 | 今昨仓必须有事实依据 | 不猜测 SHFE/INE 平仓 Offset |
| DAY-001 | 换日重置授权与日内状态 | 不继承旧周期、旧授权 |
| DAY-002 | 昨日迟到回报只记账 | 不恢复旧周期或旧策略动作 |
| RT-001 | Owner 崩溃后安全恢复 | 新 Boot、重新同步、默认 DISARMED |
| UI-001 | 用户可处理的错误闭环 | UI 展示、操作、回执和恢复结果一致 |

P0 定义应聚焦可能导致错误交易/持仓/授权，或用户无法自行恢复的故障。P1 用于重要业务功能、自动恢复和关键数据一致性。具体测试用例的风险标签必须逐条审定，不能简单把整个模块统一标为 P0。

## 7. Registry / Manifest 改造建议

保留 AST 静态发现能力，调整元数据职责：

- 不再以文件名自动推导风险等级。
- 不再把 T1/T2 作为测试深度和耗时的混合指标。
- 每个测试模块仍可有默认元数据，但 P0/P1 核心用例需要明确业务合同。
- 新增测试若没有风险标记，允许暂时标为 UNTRIAGED，但不得进入 ReleaseGate 的“已覆盖”统计；核心目录新增用例应要求明确标记。
- Manifest 应能区分测试未运行、跳过、阻塞和通过；P0 的 SKIP/BLOCKED/NOT_RUN 均不能被统计为通过。
- Affected Profile 在映射未验证前保持 fail-closed，不缩小范围。
- `coverage-map.json` 必须引用真实存在的测试 ID / 场景 ID，并标注替代验证状态，不能仅记录模块名称。

建议的最小元数据：

```json
{
  "risk": "P0",
  "layer": "L3",
  "contracts": ["ORD-002"],
  "profiles": ["PRFast", "ReleaseGate"]
}
```

不要求每个普通测试都填写复杂元数据。

## 8. 测试执行入口建议

保留 `qa/test_runner.py` 作为唯一权威入口。先核对 `qa/check.py`、脚本和现有 Profile 的调用关系，再决定是包装调用还是移除重复执行逻辑。

建议的执行集合：

- PRFast：静态检查、纯逻辑快速测试、P0 关键组件测试、少量 SmokeE2E。
- PRFull：完整离线单测、交易 E2E、Desktop E2E、恢复场景。
- ReleaseGate：完整离线回归、全部核心 E2E、候选 SHA/测试资产证据。
- NightlyStress：固定种子状态序列、多合约、多交易日、长时间和压力测试。
- SimNow / Windows 实包：独立授权验收，不混入离线 FakeBroker 结果。

当前 ReleaseGate 已有完整离线测试与 E2E 的组合基础，不应另建平行 Runner。

## 9. 后续逐用例审计方法

逐条审计时，每个测试记录以下信息：

1. 测试 ID 与文件位置。
2. 保护的业务合同。
3. 实际测试层级及外部依赖。
4. 真实生产入口是否被调用。
5. 使用的 Fake/Stub 是否只模拟外部事实，是否错误替代生产逻辑。
6. 关键断言检查业务结果还是内部调用细节。
7. 是否有独立 Oracle / 对照事实。
8. 是否与其他测试重复；重复的是输入、执行路径还是业务合同。
9. 历史 Bug 是否有最小复现。
10. 最终决定：保留、改造、迁移、合并、删除。
11. 删除/合并时的替代测试 ID 和负向验证证据。

**禁止只凭测试名称、行数、覆盖率或文件所在目录决定删除。**

## 10. PR-1 验收标准

本 PR 仅新增本审计文档。后续完整资产审计完成前，不应宣称 1,114 个用例已逐一审核。

PR-1 后续审计工作完成时，必须交付：

- 88 个模块逐模块处理清单。
- 对应 1,114 个测试 ID 的逐用例结论，或明确标注尚未审计的范围。
- P0/P1 合同与现有测试的双向映射。
- E2E 场景与旧测试替代关系。
- 候选删除项及其替代验证证据。
- 可执行的 PR-2 改造清单。

## 11. 明确不在本 PR 范围内

- 不修改生产交易逻辑。
- 不批量改写测试。
- 不删除旧测试。
- 不重建 FakeBroker / Oracle / E2E Runner。
- 不引入大型第三方测试框架。
- 不为追求目录整齐而移动全部测试文件。
