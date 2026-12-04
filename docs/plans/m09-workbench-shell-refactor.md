# M09：Trading Workbench 壳层职责拆分方案

> **状态**：`WAVES_0_TO_4_COMPLETED`（`1fc9ec1`：`workbench.py` 已由 3,134 行降至 1,048 行，拆出 `workbench_shell/{host,maintenance,commands,runtime_bridge,session_tools}.py` 并加入 `static_gate.py` 边界守卫；16 个 Workbench/桌面回归单测模块 217/217 PASS；Wave 5 `workbench_layout.py` 薄壳整理按需推进）
> **归属**：[medium-term-architecture-optimization.md](medium-term-architecture-optimization.md) M09
> **前置背景**：[workbench-componentization.md](workbench-componentization.md) 已将页面组件拆入 `desktop/workbench_ui/`，但壳层主体仍高度集中。
> **现行合同约束**：[AGENTS.md](../../AGENTS.md)、[workbench.md](../workbench.md)、[runtime.md](../runtime.md)、[scripts/static_gate.py](../../scripts/static_gate.py)

---

## 1. 现状与痛点

完成 M01（SDK Adapter）与 M03（Controller / Runner）拆分后，**桌面工作台壳层已成为全仓库最大的复杂度中心**：

| 文件 | 行数 | 类 / 方法数 | 当前承载的混杂职责 |
| --- | --- | --- | --- |
| [desktop/workbench.py](../../src/online_trader/desktop/workbench.py) | 3,134 | `WorkbenchWindow`（134 方法）+ `_WorkbenchRequest` + `_RuntimeShutdownWorker` | IPC 连接/生命周期监控、命令构造与二次确认、Runtime 维护停机/热切账号/参数重启、账号选择与定时启动、投影渲染与窗口退出 |
| [desktop/workbench_layout.py](../../src/online_trader/desktop/workbench_layout.py) | 1,702 | `WorkbenchLayout`（156 方法） | 页面装配、19+ 组件协调、大量历史兼容属性转发、行情读取排队/缓存与告警聚合 |

直接问题：
1. 维护流程（切账号、改参重启、更新停机）与高频渲染、IPC 回调、人工报撤单逻辑共享同一个 3,134 行类的全部实例属性，单点改动影响面难以评估。
2. `WorkbenchWindow` 公开方法被 15 个测试模块直接调用或通过 `patch('online_trader.desktop.workbench.QMessageBox', ...)` 打桩，缺乏清晰的模块边界与显式宿主契约。
3. 如果照搬 M03 的隐式 Mixin 拆分方式（靠 `self` 隐式读写属性 + 大量 `getattr(self, ...)`），只会把单文件变成多文件隐式耦合，无法真正降低理解与维护成本。

---

## 2. 设计原则与硬边界

1. **只拆壳层，不另建第二套界面**：对外仍保持唯一 `WorkbenchWindow` + `WorkbenchLayout` 入口（`online-trader-desktop --runtime-root`）。
2. **显式宿主 `Protocol` / 协作对象优先，禁止新增隐式 `getattr(self, ...)`**：
   - 每个拆出模块放在独立包 `src/online_trader/desktop/workbench_shell/` 下；
   - 通过显式 `Protocol` 声明所依赖的 `WorkbenchWindow` 状态与回调，或以显式协作器（持有受限 `host` 引用）组织，避免无约束 Mixin。
3. **严格守住 `static_gate.py` 依赖方向**：
   - `desktop/workbench_ui/*` 严禁反向导入 `desktop/workbench_shell/*`；
   - 同步将 `'online_trader.desktop.workbench_shell'` 加入 [scripts/static_gate.py](../../scripts/static_gate.py) 的 `WORKBENCH_SHELL_MODULES` 守卫列表。
4. **保持既有交易安全合同零变化**：
   - `DISARMED` 零自动发单、过期快照下仅放行 `OWNER_RECHECK_OPERATIONS` 并由 Owner 复核、撤单/平仓二次确认与 `target_revision` 绑定、无平仓维护停机与账户冷切换规则保持严格等价；
   - **GUI 线程边界不变**：不引入新的阻塞等待或网络 I/O，不改变定时器所有者与 `closeEvent` 清理顺序。
5. **保持测试兼容与打桩锚点透明**：
   - `WorkbenchWindow` 保留现有公开方法名作为薄转发门面；
   - 对被测试 patch 的外部依赖（如 `QMessageBox`、`QFileDialog`、`shutdown_runtime_and_wait` 等），在开工前先盘点 15 个测试模块的 patch 路径，通过宿主注入工厂或在薄门面处传入，严禁靠改坏测试来适配拆分。
6. **分波小步、每波独立可验可提交**：不混杂无关格式化或业务行为修改；若顺带发现真实 Bug，拆独立提交。

---

## 3. 目标模块拓扑

```text
src/online_trader/desktop/
├── workbench.py                     # 薄壳门面：WorkbenchWindow.__init__、投影渲染、只读属性、窗口/托盘退出（目标 ~650–800 行）
├── workbench_layout.py              # 页面装配与组件协调（Wave 5 后续整理）
├── workbench_shell/                 # 新增：壳层协作模块（纳入 WORKBENCH_SHELL_MODULES 静态边界）
│   ├── __init__.py
│   ├── host.py                      # WorkbenchHost Protocol 与弹窗/依赖注入契约
│   ├── maintenance.py               # Wave 1：Runtime 维护停机、参数保存与重启、无平仓切账号、更新重启编排
│   ├── commands.py                  # Wave 2：启停策略、手动开平仓、撤单、核对、接管、命令绑定与确认弹窗
│   ├── runtime_bridge.py            # Wave 3：IPC 连接附着、生命周期事件、挂起命令追踪、断线恢复与健康探测
│   └── session_tools.py             # Wave 4：账号选择器、定时启动、报表/配置/数据目录等辅助窗口入口
└── workbench_ui/                    # 既有纯组件层（严禁反向依赖 workbench_shell / workbench）
```

---

## 4. 分波实施计划

### Wave 0：保护网与测试锚点盘点（前置，0.5 天）

- 盘点全部 15 个引用 `WorkbenchWindow` 的测试模块中的 `patch('online_trader.desktop.workbench....')` 清单：
  - `test_runtime_workbench.py`、`test_workbench.py`、`test_workbench_tray.py`、`test_desktop_startup.py`、`test_parameter_tools_desktop.py`、`test_dsv_workbench_parity.py`、`test_dev45_review_fixes.py`、`test_dev46_rollover_and_pending.py`、`test_dev51_special_cases.py`、`test_dsv_rollover.py`、`test_account_convergence.py`、`test_invalid_contract_handling.py`、`test_market_permissions_and_auction.py`、`test_runtime_fault_isolation.py`、`test_runtime_market_continuity.py`。
- 补充无头 Qt 冒烟用例覆盖关键对话框/主窗口核心动作的契约断言（需用户显式授权测试）。
- 更新 `scripts/static_gate.py`，注册 `online_trader.desktop.workbench_shell` 到 `WORKBENCH_SHELL_MODULES`。

### Wave 1：提取维护与生命周期编排 → `workbench_shell/maintenance.py`（低风险，优先）

- **迁出范围（约 530 行）**：
  - `_RuntimeShutdownWorker`（L39–57）
  - `_inspect_runtime_for_maintenance`（L2221–2227）、`switch_runtime_account`（L2229–2369）
  - `_confirm_and_stop_runtime`（L2606–2667）、`_run_runtime_shutdown`（L2669–2704）
  - `save_runtime_parameters`（L2706–2883）、`_persist_next_boot_profile`（L2885–2895）、`_restart_runtime_with_profile`（L2897–2988）
  - `prepare_update_restart`（L3070–3105）
- **原因**：自成闭环、不参与高频 tick/投影刷新、单函数最长（178L / 141L / 92L），拆分收益最大、风险最低。
- **验收**：`compileall` + `static_gate.py` +（获准后）`test_runtime_workbench.py`、`test_workbench_tray.py`、`test_desktop_startup.py` 全量通过。

### Wave 2：提取交易命令与人工操作 → `workbench_shell/commands.py`（高安全敏感，独立提交）

- **迁出范围（约 460 行）**：
  - 策略启停与风险控制：`policy`、`send`、`_action`、`start_strategy`、`_command_binding`、`arm`、`pause_entries`、`set_symbol_entries`、`flatten`、`reconcile`
  - 平仓与目标 revision：`close_selected`、`close_manual_cycle`、`manual_close_all`、`_request_close_positions`、`_review_close_positions`、`_confirm_manual_close_all`、`_manual_close_params`、`_cycle_target_revision`
  - 撤单、手动开仓与接管：`cancel_selected`、`cancel_manual_children`、`cancel_entries`、`cancel_account`、`manual_open`、`submit_manual`、`adopt_selected`、`query_order_archive`、`import_historical_orders`、`receipt`
- **硬边界**：不修改任何 `operation` 名称、`command_id` 生成、`OWNER_RECHECK_OPERATIONS` 集合或二次确认逻辑。
- **验收**：`compileall` + `static_gate.py` +（获准后）全部 15 个 Workbench 关联单测与 `DesktopE2E` 通过。

### Wave 3：提取 Runtime IPC 桥接与恢复状态机 → `workbench_shell/runtime_bridge.py`

- **迁出范围（约 560 行）**：
  - `_WorkbenchRequest`（L60–145）
  - `_attach_runtime_pipe`、`_detach_runtime_client`、`_start_job`、`_job_result`、`_job_failed`、`_finished`
  - `_runtime_updated`、`_runtime_client_state_changed`、`_runtime_client_connection_changed`、`_runtime_command_changed`、`_sync_runtime_pending`、`enqueue_runtime_history`、`_runtime_query_result`、`_runtime_query_failed`、`refresh_history_reports`
  - `_runtime_observed`、`_runtime_unavailable`、`_runtime_lifecycle_changed`、`_start_runtime_submit`、`_start_runtime_receipt`、`_prompt_unresolved_command_recovery`、`force_recover_workbench`、`_recovery_feedback`、`_recovery_sync_timeout`、`_observe_connection_recovery`、`reconnect`、`_restart_connection_query`、`_update_connection_recovery`、`published_snapshot_expired`、`published_snapshot_age`、`snapshot_age_tier`
  - `refresh_monitor`、`_monitor_result`、`_monitor_failed`、`_monitor_finished`
- **验收**：重点核对未知命令回执恢复、断线重连超时（`RECONNECT_TIMEOUT_NS`）、`OWNER_REPLACED` / `OWNER_CRASHED` 生命周期流转与 `test_runtime_fault_isolation.py`。

### Wave 4：提取账号选择器与辅助工具入口 → `workbench_shell/session_tools.py`

- **迁出范围（约 270 行）**：
  - 账号解析与选择：`_resolve_runtime_root`、`_portable_store_and_account`、`_read_account_login`、`display_account`、`open_accounts`、`select_account`、`_account_picker_options`、`account_picker_state`、`_runtime_account_picker_state`、`attach_selected`、`use_account`、`_attach_account`
  - 定时启动：`arrange_timed_start`、`cancel_timed_start`、`check_timed_start`
  - 外部/只读工具窗口：`open_reports`、`open_data`、`open_session`、`open_settings`、`open_legacy_daily_report`
- **成果目标**：`desktop/workbench.py` 降至 ~700–900 行，聚焦窗口装配、`_enable_commands`、`render_view`、`closeEvent` 与 `run()`。

### Wave 5（可选后续）：`workbench_layout.py` 薄壳清理

- 在 Wave 1–4 稳定验收后再单独推进：
  - 盘点 `WorkbenchLayout` 中 156 个方法里的纯历史兼容属性转发（如逐个转发子面板按钮/标签），能由测试/调用方直接访问领域面板的按波收敛；
  - 将行情读取与缓存编排（`load_manual_catalog` / `_apply_cached_catalog` / `subscribe_reference_quotes` / `reference_quotes_*`）与告警协调拆出为独立协作器，使 `workbench_layout.py` 回归纯布局与页面装配。

---

## 5. 完成标准（Definition of Done）

- `desktop/workbench.py` 拆分为职责清晰的壳层模块（目标 < 950 行），无新增隐式 `getattr(self, ...)` 或宽泛 `except Exception: pass`。
- `scripts/static_gate.py` 全量通过，且守卫 `workbench_ui` 不得反向导入 `workbench_shell`。
- 在用户授权后，15 个 `WorkbenchWindow` 相关单测模块 + `DesktopE2E` Profile 全量 `PASS`，且无未清理的 `QThread` / `QTimer` 泄漏。
- 实机启动 `OnlineTrader` 源码工作台复核：冷启动附着、参数保存/重启、切账号、手动开平撤单、托盘最小化与退出流程行为与重构前一致。
