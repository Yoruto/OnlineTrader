---
name: workbench-ui-dev
description: Develop, refactor, or review the OnlineTrader PySide6 Trading Workbench UI (desktop/workbench.py, workbench_layout.py, desktop/workbench_shell/*, desktop/workbench_ui/*, TradeParametersPanel, SymbolEditorDialog, MarketFeedMonitorPanel, AlgoExecutionPanel, StandaloneReportsWindow, UiHangMonitor).
---

# PySide6 Trading Workbench UI Development

Start with [AGENTS.md](../../../AGENTS.md), [workbench.md](../../../docs/workbench.md), [architecture.md](../../../docs/architecture.md), and [storage.md](../../../docs/storage.md). Also read [diagnostics.md](../../../docs/diagnostics.md) when modifying `UiHangMonitor`, diagnostic event schemas, redaction, or evidence sinks. For Owner/execution/risk logic, use `standalone-runtime-dev`; for incident log triage, use `live-trading-diagnostics`.

## Core UI & concurrency invariants

1. **Single Control Surface & Thread Ownership**:
   - `WorkbenchWindow` / `WorkbenchLayout` is the sole GUI control surface (read-only projection + local command client); never create a second GUI or bypass `WorkbenchWindow` for trading commands.
   - Mutate Qt widgets strictly on the GUI thread. Never execute unbounded waits, blocking network/SDK I/O, or heavy SQLite/export queries on the GUI thread.
   - Offload slow reads/logs/exports to worker threads (`WorkbenchMarketCoordinator`, `workbench_ui/log_worker.py`, `workbench_ui/export_worker.py`, `StandaloneReportsWindow` `QThread` exporters) and invalidate in-flight results immediately on account reset/switch.
2. **Shell vs Componentized Panel Boundaries (`desktop/workbench_shell/` vs `desktop/workbench_ui/`)**:
   - Shell modules in `desktop/workbench_shell/` (`host.py` explicit `WorkbenchHost`/`MarketLayoutHost` Protocols, `commands.py`, `maintenance.py`, `runtime_bridge.py`, `session_tools.py`, `market_reads_coordinator.py`) coordinate IPC, `CommandBus`, OCC `target_revision` binding, cold account switching, and maintenance restarts.
   - Feature panels in `desktop/workbench_ui/` (`MarketOverview`, `StrategyPositionsPanel`, `OrdersPanel`, `AccountHistoryPanel`, `ManualTradingPanel`, `ParameterWorkspace`, `AccountSettingsPanel`, `ConnectionMonitorPanel`, `EquityPanel`, `DiagnosticsPanel`, `SessionHoursPanel`, `HomeAttentionPanel`, `MarketFeedMonitorPanel`, plus `view_state.py`) own their widgets, pure view display state, and timer/worker teardown.
   - **Static import boundary (`scripts/static_gate.py` `WORKBENCH_SHELL_MODULES`)**: `desktop/workbench_ui/*` MUST NOT import `workbench`, `workbench_layout`, `workbench_shell`, `runtime_client`, or `runtime_bootstrap`. Panels exchange data only via explicit parameters, signals, or callbacks, and stop all timers/workers cleanly on confirmed exit.
3. **Layout Stability (Anti-Jitter Rules)**:
   - Do **not** wrap `监控合约` or `交易参数与模板` in an outer `QScrollArea` (tables and parameter panels scroll internally).
   - In `symbol_grid`, never mix `ResizeToContents` and `Stretch` on columns updated by high-frequency snapshots.
   - Set `QSizePolicy.Ignored` on dynamically changing status `QLabel`s; disable horizontal scrollbars and reserve vertical scrollbar space in dialog `QScrollArea`s.
   - Use off-tab deferred incremental cell updates for high-frequency panels (e.g., `MarketFeedMonitorPanel` renders read-only P2 dual-feed stats in Beijing time with ms precision without reading raw recording files).
4. **CommandBus, Projection & OCC Boundaries**:
   - `CommandBus` is strictly in-process (max 64 pending entries; never persisted to `QSettings` or registry) and **never auto-resends on timeout** (only queries the original `command_id`).
   - `MANUAL_CLOSE` and `MANUAL_CLOSE_ALL` must carry `target_revision` (`E_SCHEMA` if missing, `E_REVISION_CONFLICT` if stale).
   - During `STALE` / `SYNCHRONIZING`, block new-risk actions (start strategy, parameter edits) while preserving `OWNER_RECHECK_OPERATIONS` risk-reducing passthrough (stop, pause opens, `CANCEL_SELECTED`, `MANUAL_CLOSE`, `MANUAL_CLOSE_ALL`, flatten-and-stop, reconcile) when target ownership exists and `E_STORAGE`/disconnect is absent.
   - Never mislabel UI `STALE` as Owner quote staleness; show market-feed staleness only on Owner `QUOTE_AGE` / `FEED_HEALTH_BLOCK` / `MARKET_FEED_<status>`.
5. **Parameters, Symbol Limits, Drafts & Preview Boundaries**:
   - `TradeParametersPanel`, `ParameterWorkspace`, and `OffsetCalculatorDialog` must preserve unsaved local drafts with conflict warnings on remote baseline sync; never silently overwrite unsaved edits or apply invalid offset outputs.
   - Open `SymbolEditorDialog` and `ParameterEditorDialog` non-blockingly via `open()` with single-instance guards.
   - Respect unified contract limits and parsing (`configuration/instrument_identity.py` & `configuration/dsv.py`): `MAX_SYMBOLS = 64` applies uniformly across `SymbolEditorDialog` (`MAX_RUNTIME_SYMBOLS = MAX_SYMBOLS`), bulk `symbol_xlsx.py` / `symbol_csv.py`, `DsvProfile`, `startup_metadata.py`, and Runtime.
   - 33-item templates, `.xlsx`/`.csv` imports, and `offset_calc` return previews only—never directly grant trading authority or overwrite active protection.
6. **Tray, Cold-Switch, Reports & Hang Monitoring**:
   - Closing the window (`X`) minimizes to tray by default while Owner maintains protection. `MONITORING` cold account switching uses `SAFE_STOP_FOR_MAINTENANCE` (never flattens). Explicit exit waits for Owner and `runtime-view-process` teardown (requiring `FLATTEN_THEN_STOP` confirmation if positions/working orders exist).
   - `StandaloneReportsWindow` / `runtime/account_cache.py` / `runtime/export.py` open `account-history.db` strictly read-only (`?mode=ro` + `PRAGMA query_only=ON`) with unified WAL checkpoint consistency and CSV formula-injection escaping.
   - `UiHangMonitor` (`desktop/ui_hang_monitor.py`) writes stall diagnostics asynchronously without blocking the UI or Owner.
7. **User-Recoverable Error UX (No Dead Ends)**:
   - Distinguish expected strategy/rule blocks and external uncontrollable states (limit-up/down, exchange halt, broker outage) from actionable software/config faults.
   - Any actionable fault shown in the UI (expired symbol, corrupted config/cache, save conflict, startup/reconnect failure) must explain the impact and provide a working in-UI recovery path or safe next step—never require users to edit JSON/SQLite, run CLI commands, or kill processes manually.
   - Recovery actions must honor trading safety boundaries (never bypass `DISARMED` or force-kill an Owner holding positions/working orders).
8. **Continuous Tradability & Binary Attribution (`AGENTS.md` §3 #9–#10)**:
   - `OrdersPanel`, `ManualTradingPanel`, and `workbench_shell/commands.py` strictly unify order/execution/position labels, filters, and confirmations into two categories: **本机人工** (locally recorded manual operations, including `MANUAL_OPEN`/`MANUAL_PENDING_CLOSE`) vs **非人工** (non-manual operations, regardless of whether initiated by local strategy).
   - Do not introduce UI-side trading blocks for position-reconciliation or order-attribution uncertainties when account data, market data, and strategy are normal (`DISPOSE_STARTUP_PENDING_POSITION` is retired).

## Verification workflow

- Routine edits: run **only** `.\.venv\Scripts\python.exe -X utf8 -m compileall -q src tests qa` (and optionally read-only `.\.venv\Scripts\python.exe -X utf8 scripts\static_gate.py`).
- Never run `tests/test_workbench.py`, `DesktopE2E`, or live/sim workbench sessions without explicit authorization for the current task.
- Report doc-vs-code discrepancies immediately as `CONFLICT / NEEDS_REVIEW`.
