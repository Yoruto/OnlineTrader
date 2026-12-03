---
name: live-trading-diagnostics
description: Investigate OnlineTrader live, simulation, or desktop incidents using read-only diagnostics logs, UI hang traces, startup failures, broker/reconcile error codes, and systematic root-cause analysis before proposing any code change.
---

# Live Trading & Desktop Incident Diagnostics

Start with [AGENTS.md](../../../AGENTS.md), [diagnostics.md](../../../docs/diagnostics.md), [HANDOVER.md](../../../docs/HANDOVER.md) §7, [runtime.md](../../../docs/runtime.md), and [workbench.md](../../../docs/workbench.md).

## Iron law: root cause before any fix

1. **No edits before evidence**: Never apply trial-and-error code fixes before locating the root cause from logs, stack traces, and source code.
2. **Strictly read-only & sanitized**: Never connect to live/sim broker accounts, never modify `<runtime-root>` state or temporary `Journal` files, and never print plaintext credentials, account passwords, or tokens (`.local/`, `diagnostics-upload.json`, `update-source.json`; mirror `diagnostics/redaction.py`).
3. **Diagnostic logs are non-authoritative**: `<runtime-root>/diagnostics/` is a best-effort observation sidecar, not a trading ledger or test pass proof. Honor coverage states (`PARTIAL` bundles; `OBSERVED_OK`, `VIOLATION`, `DEGRADED`, `INCONCLUSIVE`, `NOT_EXERCISED`, `NOT_APPLICABLE`).

## Phase 1: Collect targeted evidence

Locate artifacts under `<runtime-root>/diagnostics/` (dev-launcher logs live separately under `%LOCALAPPDATA%\OnlineTrader\dev-launcher`):
- **Startup failures (`E_STARTUP_METADATA`)**: Read `startup-failure.json` (`message` / `detail`) for expired symbols, non-`FUTURE` contracts, CZCE horizon mismatches, or metadata fetch failures (`runtime/desktop_bootstrap.py`, `runtime/startup_metadata.py`).
- **UI hangs / freezes**: Read `ui-hang-diagnostics.jsonl` (main-thread 16-frame stacks, default 5s threshold, `UI_HANG_RECOVERED`) and `ui-hang-faulthandler.log` (all-thread dumps, 512 KiB cap) from `desktop/ui_hang_monitor.py`.
- **Execution, risk & order lifecycle**: Inspect `ONLINE_TRADER_DIAGNOSTIC_EVENT/1` streams, correlating by `runtime_boot_id`, `account_pseudonym`, `configuration_revision`, and `event_seq`. Keep `execution_journal_event_seq` (trading chain) separate from `history_snapshot_seq` (history cache).
- **Structural rejects**: Check `order_diagnostics.py` classifications (`EXCHANGE_OPEN_OR_POSITION_LIMIT`, `SELF_TRADE_PREVENTED`, `INVALID_ORDER_PARAMETERS`, `INSUFFICIENT_FUNDS`).

## Phase 2: High-frequency code-to-cause triage map

| Symptom / Code | Immediate Diagnostic Focus |
| --- | --- |
| No auto-orders after start | Standalone boots `DISARMED` (fact sync + Plan B preview only) until user arms strategy. |
| `E_STARTUP_METADATA` | Inspect `startup-failure.json` and `configuration/instrument_identity.py` / `startup_metadata.py`. |
| `CROSS_DAY_MANUAL_REVIEW_REQUIRED` | Prior-day unresolved abnormal order. Regular auto/manual `RECONCILE` is intentionally blocked; verify Scheme A conditions in `controller.py` (no broker presence/`native_id`/trades/alive orders, exact position-vs-lot match; trade-first invalidation; global open disarm). |
| `RECONCILE_PROBE_TIMED_OUT_WAITING_EXIT` | Single-live-thread probe timed out and prior thread has not exited yet; abnormal contract stays isolated while healthy contracts continue. |
| `EXTERNAL_ORDER_PRICE_CONFLICT` | Reverse external working order may cross protective or detached reduce price; requires manual cancellation of the external order (`manual_cancel_required`). |
| `STALE` vs `QUOTE_AGE` / `FEED_HEALTH_BLOCK` / `MARKET_FEED_<status>` | `STALE` is Workbench projection lag; `OWNER_RECHECK_OPERATIONS` are allowed only when an existing target ownership baseline is available, no disconnect or `E_STORAGE` failure exists, and Owner revalidates current authoritative state. `QUOTE_AGE` / `FEED_HEALTH_BLOCK` is the Owner market freshness gate (blocks **new opens only**, never protective exits/cancels). `DSV_QUOTE_AGE_EXCEEDED` is Legacy-only. |
| Optional CTP feed errors / exits | Shadow-only (`TQ_ONLY`/`DUAL_OBSERVE`); verify errors stay isolated in `gateway/ctp_worker.py` / `dsv_runtime/market_feed.py` and never block Owner. |

## Phase 3: Trace boundaries & report honestly

1. Trace backward across component boundaries: `Workbench UI -> CommandBus/Named Pipe -> runtime-view -> StandaloneDsvOwner -> ExecutionPlanner/OrderRisk -> ExplicitOrderController/Journal -> DsvSdkAdapter/Broker`.
2. Compare the failing path against the expected working path and recent `git log` changes on the implicated files.
3. Structure every diagnostic report into three explicit sections before proposing any fix:
   - **Confirmed Root Cause** (backed by exact log lines, event sequences, and source file/line references);
   - **Working Hypotheses** (plausible explanations not yet proven);
   - **Missing Evidence Needed** (specific logs, timestamps, or snapshots required to close uncertainty).
4. If the evidence reveals a doc-vs-code contradiction, report `CONFLICT / NEEDS_REVIEW`. If proposing a code fix afterward, switch to `standalone-runtime-dev`, `workbench-ui-dev`, or `trading-change-review` as appropriate.
5. When a confirmed incident required manual file/DB edits, CLI commands, or process termination to recover, explicitly flag the missing in-UI recovery path as a follow-up usability/safety gap.
