---
name: standalone-runtime-dev
description: Develop or debug OnlineTrader Standalone Trading Runtime, Target Owner, market health/freshness recovery, maintenance lifecycle, Workbench UI (TradeParametersPanel, reports, UiHangMonitor), or diagnostics.
---

# Standalone Trading Runtime Development

Start with [AGENTS.md](../../../AGENTS.md), [architecture.md](../../../docs/architecture.md), [runtime.md](../../../docs/runtime.md), and [workbench.md](../../../docs/workbench.md). Check [storage.md](../../../docs/storage.md) and [diagnostics.md](../../../docs/diagnostics.md) when touching persistence, exports, or error/event contracts.

## Core invariants

1. **Single Owner / Single Sender / Single SQLite Writer**: Only `StandaloneDsvOwner` holds `DsvSdkAdapter` and writes the per-boot temporary `Journal` (deleted on exit; never handed off across boots). Broker account is the sole authority for positions, orders, trades, and funds.
2. **`DISARMED` Safety & Convergence**: `DISARMED` syncs facts and previews Plan B targets only—never sends orders or cancels. `ARMED` converges Actual to Target (including non-configured contracts -> `0`). Never treat `position_known=False` as 0 (`DEFERRED_FACTS_INCOMPLETE`).
3. **`commit-before-send` & `UNKNOWN` Reservation**: Persist child intent before SDK call; keep max remaining reservation on `SEND_POSSIBLE`/`UNKNOWN` and `CancelPending`. All exit paths share one net remaining exit target.
4. **Market Health & Quote Freshness (`market_health.py`, `runner.py`, `controller.py`)**:
   - `quote_fresh_for_open` and `FEED_ENTRY_BLOCKED_STATES` (`FEED_SUSPECTED_STALLED`, `RECONNECTING`, `RESYNCHRONIZING`, `CLOCK_UNCERTAIN`, `OWNER_STALLED`) gate **new opens only** (`QUOTE_AGE`, `FEED_HEALTH_BLOCK`, projection `MARKET_FEED_<status>`). Never block protective exits or cancels on open quote-age checks.
   - Unsent opens deferred by `QUOTE_REVISION_CHANGED`, `NATIVE_QUOTE_NOT_CURRENT`, or `QUOTE_AGE` stay `AWAITING_FRESH_QUOTE` without failure penalty until a newer fresh quote arrives.
   - `BROKER_MARKET_PHASE` uses `(5, 15, 30, 60)`s backoff with `awaiting_status_transition`; stuck convergence/external cancels retry every 5s (up to 4 attempts) then probe every 120s (up to 12 total).
5. **Maintenance Lifecycle (`maintenance_policy.py`, `shutdown.py`)**:
   - Derive `MONITORING` / `TRADING` / `DRAINING` solely from `ResponsibilitySummary` (`NONE`/`ACTIVE`/`DRAINING`/`UNKNOWN`).
   - `SAFE_STOP_FOR_MAINTENANCE` (`SWITCH_ACCOUNT`, `UPDATE`, `RESTART_CONFIG`) emits `DSV_MAINTENANCE_COMPLETION/1` and must **never** trigger `FLATTEN_THEN_STOP`.
6. **Workbench Boundaries**:
   - `CommandBus` is in-process only (max 64, never persisted, never auto-resent on timeout); `MANUAL_CLOSE*` requires `target_revision`.
   - `TradeParametersPanel`, `SymbolEditorDialog` (`MAX_RUNTIME_SYMBOLS = 11`), `symbol_xlsx.py` / `symbol_csv.py`, and `OffsetCalculatorDialog` preserve unsaved drafts on remote baseline sync and warn on sync conflict; preview actions never grant trading authority.
   - `StandaloneReportsWindow` / `runtime/export.py` opens `account-history.db` strictly read-only (`?mode=ro` + `PRAGMA query_only=ON`).
   - `UiHangMonitor` logs stalls (`ui-hang-diagnostics.jsonl`, `ui-hang-faulthandler.log`) asynchronously without blocking the UI or Owner.

## Verification workflow

- Routine source edits: run **only** `.\.venv\Scripts\python.exe -X utf8 -m compileall -q src tests qa`.
- Never run unit/E2E tests, connect to broker accounts, place/cancel orders, or build packages without explicit authorization for the current task.
- When authorized to add/rename/delete `unittest` cases, sync `qa/test_manifest.json` via `.\.venv\Scripts\python.exe -X utf8 qa\test_registry.py --refresh` and verify with `qa\test_registry.py`.
- If docs conflict with source code, report `CONFLICT / NEEDS_REVIEW` immediately instead of silently masking defects.
