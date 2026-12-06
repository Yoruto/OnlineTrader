---
name: standalone-runtime-dev
description: Develop or debug OnlineTrader Standalone Trading Runtime, Target Owner, unified order risk & execution planning, reconcile probes & cross-day recovery, contract identity & startup metadata, optional read-only CTP dual market-feed, market health/freshness recovery, and maintenance lifecycle.
---

# Standalone Trading Runtime Development

Start with [AGENTS.md](../../../AGENTS.md), [architecture.md](../../../docs/architecture.md), [runtime.md](../../../docs/runtime.md), and [storage.md](../../../docs/storage.md). Check [HANDOVER.md](../../../docs/HANDOVER.md) for module maps, and read [diagnostics.md](../../../docs/diagnostics.md) when modifying diagnostic event schemas, redaction, evidence sinks, or uploads. For PySide6 Workbench UI use `workbench-ui-dev`; for incident log triage use `live-trading-diagnostics`; for diff/PR audits use `trading-change-review`.

## Core invariants

0. **Continuous Tradability & Binary Attribution Principles (Top Design Principles — see `AGENTS.md` §3 #9–#10)**:
   - **Non-blocking tradability**: As long as **account data is normal, market data is normal, and strategy is normal**, the system MUST remain able to trade. No reconciliation or attribution issue (e.g., unable to reconcile positions, unable to determine order status/origin) may block trading.
   - **Binary classification only**: Classify and process all orders, executions, and positions strictly into two categories: **(a) locally recorded manual operations** and **(b) non-manual operations (regardless of whether produced by local strategy or elsewhere)**. Handle convergence, closes, cancels, budgets, and protection using only these two categories.
   - *Alignment note (`CONFLICT / NEEDS_REVIEW`)*: Existing legacy mechanisms below (such as `UNKNOWN` blocking, `CROSS_DAY_MANUAL_REVIEW_REQUIRED` global disarm, `STARTUP_EVIDENCE_PENDING` isolation, `EXTERNAL_ORDER_PRICE_CONFLICT` blocks, and multi-category external/strategy/unproved splits) reflect current codebase state and conflict with these target principles; align future designs and refactors toward these two principles without misrepresenting unchanged legacy code as already migrated.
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
6. **Contract Identity, Startup Metadata & Maintenance Lifecycle (`instrument_identity.py`, `startup_metadata.py`, `maintenance_policy.py`, `shutdown.py`)**:
   - Use unified contract parsing in `configuration/instrument_identity.py` (no offline month generation; enforce exchange ownership, CZCE horizon, three-state catalog, and contract expiry/horizon across runtime and CSV/XLSX imports).
   - Derive `MONITORING` / `TRADING` / `DRAINING` solely from `ResponsibilitySummary` (`NONE`/`ACTIVE`/`DRAINING`/`UNKNOWN`).
   - `SAFE_STOP_FOR_MAINTENANCE` (`SWITCH_ACCOUNT`, `UPDATE`, `RESTART_CONFIG`) emits `DSV_MAINTENANCE_COMPLETION/1` and must **never** trigger `FLATTEN_THEN_STOP`.
7. **Storage & Control-Plane Boundaries (`runtime/account_cache.py`, `runtime/export.py`, `dsv_storage/journal.py`)**:
   - Keep `account-history.db` as a rebuildable cache with unified WAL checkpoint consistency and strictly read-only report/export readers (`?mode=ro` + `PRAGMA query_only=ON`).
   - Trading commands arrive only through the same-user Named Pipe / `CommandBus` (`MANUAL_CLOSE*` requires `target_revision`); ignore deprecated `runtime-control.json`, `private/operators.json`, watchdog, and handoff files.

## Verification workflow

- Routine source edits: run **only** `.\.venv\Scripts\python.exe -X utf8 -m compileall -q src tests qa` (and optionally read-only `.\.venv\Scripts\python.exe -X utf8 scripts\static_gate.py`).
- Never run unit/E2E tests, connect to broker accounts, place/cancel orders, or build packages without explicit authorization for the current task.
- When authorized to add/rename/delete `unittest` cases, sync `qa/test_manifest.json` via `.\.venv\Scripts\python.exe -X utf8 qa\test_registry.py --refresh` and verify with `qa\test_registry.py`.
- If docs conflict with source code, report `CONFLICT / NEEDS_REVIEW` immediately instead of silently masking defects.
