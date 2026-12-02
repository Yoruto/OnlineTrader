---
name: standalone-runtime-dev
description: Develop or debug OnlineTrader Standalone Trading Runtime, Target Owner, unified order risk & execution planning, reconcile probes & cross-day recovery, optional read-only CTP dual market-feed, market health/freshness recovery, maintenance lifecycle, componentized Workbench UI (desktop/workbench_ui, TradeParametersPanel, MarketFeedMonitorPanel, reports, UiHangMonitor), or diagnostics.
---

# Standalone Trading Runtime Development

Start with [AGENTS.md](../../../AGENTS.md), [architecture.md](../../../docs/architecture.md), [runtime.md](../../../docs/runtime.md), and [workbench.md](../../../docs/workbench.md). Check [storage.md](../../../docs/storage.md), [diagnostics.md](../../../docs/diagnostics.md), and [HANDOVER.md](../../../docs/HANDOVER.md) when touching persistence, exports, error/event contracts, or cross-module changes.

## Core invariants

1. **Single Owner / Single Sender / Single SQLite Writer**: Only `StandaloneDsvOwner` holds `DsvSdkAdapter` and writes the per-boot temporary `Journal` (deleted on exit; never handed off across boots). Broker account is the sole authority for positions, orders, trades, and funds.
   - **Approved Limited Exception**: An optional read-only CTP `MdApi` subprocess (`gateway/ctp_worker.py`, `gateway/ctp_market.py`, `dsv_runtime/market_feed.py`, config `<runtime-root>/market-data.json` `ONLINE_TRADER_MARKET_DATA/1`) is allowed for P1/P2 shadow observation (`TQ_ONLY` / `DUAL_OBSERVE`; `DUAL_SELECTED` primary switch is not open yet). It must never create `TraderApi`, touch the control pipe or `Journal`, or affect TqSdk strategy signals, order intents, or `FEED_ENTRY_BLOCKED_STATES`.
2. **`DISARMED` Safety & Convergence**: `DISARMED` syncs facts and previews Plan B targets only—never sends orders or cancels. `ARMED` converges Actual to Target (including non-configured contracts -> `0`). Never treat `position_known=False` as 0 (`DEFERRED_FACTS_INCOMPLETE`).
3. **Unified Order Risk, Execution Planning & `UNKNOWN` Reservation (`order_risk.py`, `execution_planner.py`, `target_execution.py`, `controller.py`)**:
   - Persist child intent before SDK call (`commit-before-send`); keep max remaining reservation on `SEND_POSSIBLE`/`UNKNOWN`, `CancelPending`, and exhausted cancel retries.
   - All exit paths share one account/contract/direction/bucket close budget (`SHFE`/`INE` split today/history buckets; external `CLOSETODAY` requires order-time + calendar proof, otherwise conservatively constrains both buckets). Only `ALIVE`, non-`sync_missing`, non-`SEND_POSSIBLE` in-flight cancels (`cancel_retry_eligible` / `cancel_coverage_qty`) count toward excess cancel coverage.
   - If a reverse external order may cross a protective or detached reduce price, block the reduce with `EXTERNAL_ORDER_PRICE_CONFLICT` and prompt manual cancellation of the external order.
   - Allocate independently provable capacity in priority order: cancels -> forced close & stop-loss -> other protective & manual closes -> authorized convergence -> ordinary opens (with optional algo refinement).
4. **Reconcile Probes & Scheme A Cross-Day Recovery**:
   - Auto diagnostic probes and manual `RECONCILE` share a strict single-live-thread background state machine (`IDLE`/`RUNNING`/`TIMED_OUT`/`COMPLETED`/`CLOSED`); never spawn a second probe before the timed-out thread exits (`RECONCILE_PROBE_TIMED_OUT_WAITING_EXIT`). Async `REQUEST_RECONCILIATION` returns `COMMITTED`.
   - Persist `broker_presence_observed` in the per-boot `Journal` immediately upon observing broker existence to permanently veto negative reconciliation in that boot.
   - Never auto-release prior-day unresolved abnormal orders (`CROSS_DAY_MANUAL_REVIEW_REQUIRED`). Restricted manual resolution requires no broker presence/native_id/trades/alive orders and exact position-vs-lot match (for convergence orders, `position_known=True` and no alive orders), triggers global disarm of remaining opens across all contracts, and is invalidated automatically by late/trade-first `TRADE` facts.
5. **Market Health & Quote Freshness (`market_health.py`, `runner.py`, `controller.py`)**:
   - `quote_fresh_for_open` and `FEED_ENTRY_BLOCKED_STATES` (`FEED_SUSPECTED_STALLED`, `RECONNECTING`, `RESYNCHRONIZING`, `CLOCK_UNCERTAIN`, `OWNER_STALLED`) gate **new opens only** (`QUOTE_AGE`, `FEED_HEALTH_BLOCK`, projection `MARKET_FEED_<status>`). Never block protective exits or cancels on open quote-age checks.
   - Unsent opens deferred by `QUOTE_REVISION_CHANGED`, `NATIVE_QUOTE_NOT_CURRENT`, or `QUOTE_AGE` stay `AWAITING_FRESH_QUOTE` without failure penalty until a newer fresh quote arrives.
   - `BROKER_MARKET_PHASE` uses `(5, 15, 30, 60)`s backoff with `awaiting_status_transition`; stuck convergence/external cancels retry every 5s (up to 4 attempts) then probe every 120s (up to 12 total), rolling back retry count on local `E_DSV_MARKET_PHASE` rejection.
6. **Maintenance Lifecycle (`maintenance_policy.py`, `shutdown.py`)**:
   - Derive `MONITORING` / `TRADING` / `DRAINING` solely from `ResponsibilitySummary` (`NONE`/`ACTIVE`/`DRAINING`/`UNKNOWN`).
   - `SAFE_STOP_FOR_MAINTENANCE` (`SWITCH_ACCOUNT`, `UPDATE`, `RESTART_CONFIG`) emits `DSV_MAINTENANCE_COMPLETION/1` and must **never** trigger `FLATTEN_THEN_STOP`.
7. **Componentized Workbench & Storage Boundaries (`desktop/workbench_ui/`, `runtime/account_cache.py`, `runtime/export.py`)**:
   - UI panels live under `desktop/workbench_ui/` and own their widgets, local UI state, and timer/worker teardown; `WorkbenchWindow` / `WorkbenchLayout` coordinate snapshots, identity checks, and `CommandBus` submission (in-process only, max 64, never auto-resent on timeout; `MANUAL_CLOSE*` requires `target_revision`).
   - `TradeParametersPanel`, `SymbolEditorDialog` (`MAX_RUNTIME_SYMBOLS = 11`, while bulk `symbol_xlsx.py`/`symbol_csv.py` and `startup_metadata.py` allow up to `64`), and `OffsetCalculatorDialog` preserve unsaved drafts on remote baseline sync; preview actions never grant trading authority.
   - `MarketFeedMonitorPanel` renders read-only P2 dual-feed stats in Beijing time with millisecond precision using off-tab deferred incremental cell updates.
   - `StandaloneReportsWindow` / `runtime/account_cache.py` / `runtime/export.py` enforce unified WAL checkpoint consistency and open `account-history.db` strictly read-only (`?mode=ro` + `PRAGMA query_only=ON`).
   - `UiHangMonitor` logs stalls (`ui-hang-diagnostics.jsonl`, `ui-hang-faulthandler.log`) asynchronously without blocking the UI or Owner.

## Verification workflow

- Routine source edits: run **only** `.\.venv\Scripts\python.exe -X utf8 -m compileall -q src tests qa` (and optionally read-only `.\.venv\Scripts\python.exe -X utf8 scripts\static_gate.py`).
- Never run unit/E2E tests, connect to broker accounts, place/cancel orders, or build packages without explicit authorization for the current task.
- When authorized to add/rename/delete `unittest` cases, sync `qa/test_manifest.json` via `.\.venv\Scripts\python.exe -X utf8 qa\test_registry.py --refresh` and verify with `qa\test_registry.py`.
- If docs conflict with source code, report `CONFLICT / NEEDS_REVIEW` immediately instead of silently masking defects.
