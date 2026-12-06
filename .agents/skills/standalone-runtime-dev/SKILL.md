---
name: standalone-runtime-dev
description: Develop or debug OnlineTrader Standalone Trading Runtime, Target Owner, unified order risk & execution planning, 8s short-TTL reconciliation & cross-day rollover, contract identity & startup metadata, optional read-only CTP dual market-feed & settlement history sync, market health/freshness recovery, and maintenance lifecycle.
---

# Standalone Trading Runtime Development

Start with [AGENTS.md](../../../AGENTS.md), [architecture.md](../../../docs/architecture.md), [runtime.md](../../../docs/runtime.md), and [storage.md](../../../docs/storage.md). Check [HANDOVER.md](../../../docs/HANDOVER.md) for onboarding and open roadmap items, and read [diagnostics.md](../../../docs/diagnostics.md) when modifying diagnostic event schemas, redaction, evidence sinks, or uploads. For PySide6 Workbench UI use `workbench-ui-dev`; for incident log triage use `live-trading-diagnostics`; for diff/PR audits use `trading-change-review`.

## Core invariants

0. **Continuous Tradability & Binary Attribution Principles (Top Design Principles — see `AGENTS.md` §3 #9–#10 & `docs/runtime.md`)**:
   - **Non-blocking tradability**: As long as **account data is normal, market data is normal, and strategy is normal**, Standalone MUST remain able to trade. Non-storage errors (`owner_tick.py`, `_PERSISTENT_DISARM_CODES = frozenset()`), single-contract issues, clock-sync warnings, or reconciliation/attribution uncertainties must NOT disarm or block trading.
   - **Binary classification only**: Classify and process all orders, executions, and positions strictly into two categories via `manual_inventory.py` + `dsv_storage/manual_origins.py`: **(a) locally recorded manual operations** and **(b) non-manual operations (regardless of whether produced by local strategy or elsewhere)**.
   - **Minimal physical guardrails retained in Standalone**: `DISARMED` zero auto-orders, initial/reconnect live broker snapshot wait, exchange session phase & open `QUOTE_AGE`, 8-second short-TTL anti-duplicate window (`_STANDALONE_UNCONFIRMED_TTL_SECONDS = 8.0`), exchange rejection backoff, and `E_STORAGE` fail-stop.
1. **Single Owner / Single Sender / Single SQLite Writer**: Only `StandaloneDsvOwner` holds `DsvSdkAdapter` and writes the per-boot temporary `Journal` (deleted on exit; never handed off across boots). Broker account is the sole authority for positions, orders, trades, and funds (`DsvSdkAdapter._capture_account_positions()` captures a unified account-level snapshot).
   - **Approved Limited Exceptions (Isolated Read-Only CTP Subprocesses)**:
     - Optional read-only CTP `MdApi` subprocess (`--ctp-md-worker`, `gateway/ctp_worker.py`, `gateway/ctp_market.py`, `dsv_runtime/market_feed.py`, config `<runtime-root>/market-data.json`) for P1/P2 shadow observation (`TQ_ONLY` / `DUAL_OBSERVE`; `DUAL_SELECTED` not open yet). Must never create `TraderApi`.
     - Short-lived read-only SimNow settlement query subprocess (`--ctp-settlement-worker`, `gateway/ctp_settlement.py`, invoked by `runtime/history_sync.py` `AccountHistorySyncWorker`) strictly calling `ReqAuthenticate`/`ReqUserLogin`/`ReqQrySettlementInfo`.
     - Neither subprocess may place/cancel orders, access the control pipe or temporary `Journal`, write authoritative trading facts, or affect TqSdk strategy signals / `FEED_ENTRY_BLOCKED_STATES`.
2. **`DISARMED` Safety & Convergence**: `DISARMED` syncs facts and previews Plan B targets only—never sends orders or cancels. `ARMED` converges Actual to Target (including non-configured contracts -> `0`, preserving provable local same-day manual positions). Never treat `position_known=False` as 0 (`DEFERRED_FACTS_INCOMPLETE`), and do not let one contract's missing metadata/facts block other contracts (`sdk_adapter.py:opening_limit()`).
3. **Unified Order Risk, Execution Planning & 8s Short-TTL Anti-Duplicate (`order_risk.py`, `execution_planner.py`, `target_execution.py`, `controller.py`, `controller_convergence.py`, `controller_reconciliation.py`, `sdk_reconciliation.py`)**:
   - Persist child intent before SDK call (`commit-before-send`).
   - On `SEND_POSSIBLE`/`UNKNOWN`/`CALL_RETURNED` in Standalone: retain max remaining reservation for `_STANDALONE_UNCONFIRMED_TTL_SECONDS = 8.0`; if live broker snapshot confirms no matching active order/trade after 8s, auto-release (`STANDALONE_TTL_AUTO_RELEASE`, event `LOCAL_ORDER_TTL_AUTO_RELEASED`) and allow late native `ORDER`/`TRADE` acks to re-bind cleanly. Reap manually triggered background probes from `COMPLETED -> IDLE`.
   - All exit paths share one account/contract/direction/bucket close budget (`SHFE`/`INE` split today/history buckets from live broker facts; `DCE`/`CZCE`/`CFFEX`/`GFEX` set `historical_first_on_combined=True`). Do not block Standalone protective exits with `EXTERNAL_ORDER_PRICE_CONFLICT`; keep single-round `CANCELLING_NON_STRATEGY_ORDERS` sequencing when actively cancelling a crossing non-manual order to avoid exchange self-trade rejections.
   - Allocate capacity in priority order: cancels -> forced close & stop-loss -> other protective & manual closes -> authorized convergence -> ordinary opens (with optional `controller_algo.py` refinement).
   - *Replacement / Legacy isolation*: Strict indefinite `UNKNOWN` hold, single-live-thread probe isolation (`RECONCILE_PROBE_TIMED_OUT_WAITING_EXIT`), `EXTERNAL_ORDER_PRICE_CONFLICT`, `STARTUP_EVIDENCE_PENDING`, and Scheme A `CROSS_DAY_MANUAL_REVIEW_REQUIRED` apply **only** to Replacement/Legacy paths (see `docs/runtime.md` §9).
4. **Cross-Day Rollover & Plan B Startup (`runner_protection.py`, `runner_preview.py`, `startup_inference.py`)**:
   - On Standalone `_roll_day()`, auto-expire prior-day unresolved local children (`CROSS_DAY_ORDER_AUTO_EXPIRED`), clear stale isolation/conflict flags, reset prior-day positions (`CROSS_DAY_RESIDUAL_POSITION_RESET`), and remain `DISARMED`.
   - Standalone `runner_preview.py` never blocks on `STARTUP_EVIDENCE_PENDING` or `trade_statistics_pending`; incomplete startup evidence degrades immediately to `PROVED` (if flat) or `UNPROVED` (if holding non-manual positions).
5. **Market Health, Quote Freshness & Permissions (`market_health.py`, `market_permissions.py`, `runner.py`)**:
   - `quote_fresh_for_open` and `FEED_ENTRY_BLOCKED_STATES` (`FEED_SUSPECTED_STALLED`, `RECONNECTING`, `RESYNCHRONIZING`, `OWNER_STALLED` — `CLOCK_UNCERTAIN` is NOT a blocker) gate **new opens only** (`QUOTE_AGE`, `FEED_HEALTH_BLOCK`, projection `MARKET_FEED_<status>`). Never block protective exits, scheduled closes, or cancels on open quote-age or `clock_unverified`.
   - Unsent opens deferred by `QUOTE_REVISION_CHANGED`, `NATIVE_QUOTE_NOT_CURRENT`, or `QUOTE_AGE` stay `AWAITING_FRESH_QUOTE` without failure penalty until a newer fresh quote arrives.
   - `BROKER_MARKET_PHASE` uses `(5, 15, 30, 60)`s backoff with `awaiting_status_transition`; stuck cancels retry every 5s (up to 4 attempts) then probe periodically every 120s without permanent cap in Standalone, rolling back retry count on local `E_DSV_MARKET_PHASE` rejection.
6. **Contract Identity, Startup Metadata, Process Identity & Maintenance (`instrument_identity.py`, `startup_metadata.py`, `maintenance_policy.py`, `shutdown.py`, `process_identity.py`, `instance_registry.py`)**:
   - Use unified contract parsing in `configuration/instrument_identity.py` (`MAX_SYMBOLS = 64`; no offline month generation; enforce exchange ownership, CZCE horizon, three-state catalog, and contract expiry/horizon across runtime and CSV/XLSX imports).
   - Derive `MONITORING` / `TRADING` / `DRAINING` solely from `ResponsibilitySummary` (`NONE`/`ACTIVE`/`DRAINING`/`UNKNOWN`); do not block maintenance on `clock_fault` or non-storage alerts.
   - `SAFE_STOP_FOR_MAINTENANCE` (`SWITCH_ACCOUNT`, `UPDATE`, `RESTART_CONFIG`) emits `DSV_MAINTENANCE_COMPLETION/1` and must **never** trigger `FLATTEN_THEN_STOP`.
   - Use `runtime-instance.json` (`instance_registry.py`) + `process_identity.py` (`GetProcessTimes` + `WaitForSingleObject`) for PID-reuse-safe liveness/exit waits, `_PipeHandleOwner` (`transport/named_pipe.py`) for IPC handle teardown, and bounded Owner scheduling (`25ms` inbound / `15ms` async hot-add tasks).
7. **Storage & Control-Plane Boundaries (`runtime/account_cache.py`, `runtime/history_sync.py`, `runtime/export.py`, `dsv_storage/journal.py`, `dsv_storage/manual_origins.py`)**:
   - Keep `account-history.db` as a rebuildable cache written serially by `BrokerHistoryWriter` (with `AccountHistorySyncWorker`) and read strictly read-only (`?mode=ro` + `PRAGMA query_only=ON`, unified WAL checkpoint consistency).
   - Trading commands arrive only through the same-user Named Pipe / `CommandBus` (`MANUAL_CLOSE*` requires `target_revision`); ignore deprecated `runtime-control.json`, `private/operators.json`, watchdog, and handoff files.

## Verification workflow

- Routine source edits: run **only** `.\.venv\Scripts\python.exe -X utf8 -m compileall -q src tests qa` (and optionally read-only `.\.venv\Scripts\python.exe -X utf8 scripts\static_gate.py`).
- Never run unit/E2E tests, connect to broker accounts, place/cancel orders, or build packages without explicit authorization for the current task.
- When authorized to add/rename/delete `unittest` cases, sync `qa/test_manifest.json` via `.\.venv\Scripts\python.exe -X utf8 qa\test_registry.py --refresh` and verify with `qa\test_registry.py`.
- If docs conflict with source code, report `CONFLICT / NEEDS_REVIEW` immediately instead of silently masking defects.
