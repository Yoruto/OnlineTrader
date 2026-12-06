---
name: live-trading-diagnostics
description: Investigate OnlineTrader live, simulation, or desktop incidents using read-only diagnostics logs, UI hang traces, startup failures, broker/reconcile error codes, and systematic root-cause analysis before proposing any code change.
---

# Live Trading & Desktop Incident Diagnostics

Start with [AGENTS.md](../../../AGENTS.md), [diagnostics.md](../../../docs/diagnostics.md), [HANDOVER.md](../../../docs/HANDOVER.md) §5, [runtime.md](../../../docs/runtime.md), and [workbench.md](../../../docs/workbench.md).

## Iron law: root cause before any fix

1. **No edits before evidence**: Never apply trial-and-error code fixes before locating the root cause from logs, stack traces, and source code.
2. **Strictly read-only & sanitized**: Never connect to live/sim broker accounts, never modify `<runtime-root>` state or temporary `Journal` files, and never print plaintext credentials, account passwords, or tokens (`.local/`, `diagnostics-upload.json`, `update-source.json`; mirror `diagnostics/redaction.py`).
3. **Diagnostic logs are non-authoritative**: `<runtime-root>/diagnostics/` is a best-effort observation sidecar, not a trading ledger or test pass proof. Honor coverage states (`PARTIAL` bundles; `OBSERVED_OK`, `VIOLATION`, `DEGRADED`, `INCONCLUSIVE`, `NOT_EXERCISED`, `NOT_APPLICABLE`).

## Phase 1: Collect targeted evidence

Locate artifacts under `<runtime-root>/diagnostics/` (dev-launcher logs live separately under `%LOCALAPPDATA%\OnlineTrader\dev-launcher`):
- **Startup failures (`E_STARTUP_METADATA`)**: Read `startup-failure.json` (`message` / `detail`) for expired symbols, non-`FUTURE` contracts, CZCE horizon mismatches, or metadata fetch failures (`runtime/desktop_bootstrap.py`, `runtime/startup_metadata.py`).
- **UI hangs / freezes**: Read `ui-hang-diagnostics.jsonl` (main-thread 16-frame stacks, default 5s threshold, `UI_HANG_RECOVERED`) and `ui-hang-faulthandler.log` (all-thread dumps, 512 KiB cap) from `desktop/ui_hang_monitor.py`.
- **Execution, risk & order lifecycle**: Inspect `ONLINE_TRADER_DIAGNOSTIC_EVENT/1` streams, correlating by `runtime_boot_id`, `account_pseudonym`, `configuration_revision`, and `event_seq`. Keep `execution_journal_event_seq` (trading chain) separate from `history_snapshot_seq` (history cache).
- **Standalone self-healing events**: Watch for `LOCAL_ORDER_TTL_AUTO_RELEASED` (8s short-TTL release), `CROSS_DAY_ORDER_AUTO_EXPIRED`, and `CROSS_DAY_RESIDUAL_POSITION_RESET`.
- **Structural rejects**: Check `order_diagnostics.py` classifications (`EXCHANGE_OPEN_OR_POSITION_LIMIT`, `SELF_TRADE_PREVENTED`, `INVALID_ORDER_PARAMETERS`, `INSUFFICIENT_FUNDS`).
- **Account history sync**: Check `history_sync_status` in `account-history.db` (read-only) and logs for `AccountHistorySyncWorker` / `--ctp-settlement-worker` (`gateway/ctp_settlement.py`; note `TQKQ` honestly reports `UNAVAILABLE`).

## Phase 2: High-frequency code-to-cause triage map

| Symptom / Code | Immediate Diagnostic Focus |
| --- | --- |
| No auto-orders after start | Standalone boots `DISARMED` (fact sync + Plan B preview only) until user arms strategy. |
| `E_STARTUP_METADATA` | Inspect `startup-failure.json` and `configuration/instrument_identity.py` / `startup_metadata.py`. |
| `LOCAL_ORDER_TTL_AUTO_RELEASED` | Expected Standalone self-healing: an unconfirmed local child exceeded 8s (`_STANDALONE_UNCONFIRMED_TTL_SECONDS = 8.0`) with no matching broker order/trade in live snapshot and was released; late native acks re-bind automatically. |
| `CROSS_DAY_ORDER_AUTO_EXPIRED` / `CROSS_DAY_RESIDUAL_POSITION_RESET` | Expected Standalone `_roll_day()` cleanup: prior-day unresolved local children expired and residual positions reset to target `0` (stays `DISARMED`). |
| `CROSS_DAY_MANUAL_REVIEW_REQUIRED` / `RECONCILE_PROBE_TIMED_OUT_WAITING_EXIT` / `EXTERNAL_ORDER_PRICE_CONFLICT` | **Replacement / Legacy paths only** (not emitted as blockers in Standalone; see `docs/runtime.md` §9). If observed on Standalone, investigate whether `owner_mode == 'STANDALONE'` / `_is_standalone()` was misconfigured. |
| `STALE` vs `QUOTE_AGE` / `FEED_HEALTH_BLOCK` / `MARKET_FEED_<status>` | `STALE` is Workbench projection lag; `OWNER_RECHECK_OPERATIONS` (including `MANUAL_CLOSE`, `MANUAL_CLOSE_ALL`, `CANCEL_SELECTED`) pass through when target ownership exists and no disconnect/`E_STORAGE` exists. `QUOTE_AGE` / `FEED_HEALTH_BLOCK` is the Owner market freshness gate (blocks **new opens only**, never protective exits/cancels; `CLOCK_UNCERTAIN` is not a blocker). `DSV_QUOTE_AGE_EXCEEDED` is Legacy-only. |
| Optional CTP feed or settlement worker errors | Both `--ctp-md-worker` (`gateway/ctp_worker.py`) and `--ctp-settlement-worker` (`gateway/ctp_settlement.py`) are isolated read-only subprocesses; verify errors stay isolated and never block Owner. |

## Phase 3: Trace boundaries & report honestly

1. Trace backward across component boundaries: `Workbench UI -> workbench_shell / CommandBus / Named Pipe -> runtime-view -> StandaloneDsvOwner -> ExecutionPlanner/OrderRisk -> ExplicitOrderController/Journal -> DsvSdkAdapter/Broker`.
2. Compare the failing path against the expected working path and recent `git log` changes on the implicated files.
3. Structure every diagnostic report into three explicit sections before proposing any fix:
   - **Confirmed Root Cause** (backed by exact log lines, event sequences, and source file/line references);
   - **Working Hypotheses** (plausible explanations not yet proven);
   - **Missing Evidence Needed** (specific logs, timestamps, or snapshots required to close uncertainty).
4. If the evidence reveals a doc-vs-code contradiction, report `CONFLICT / NEEDS_REVIEW`. If proposing a code fix afterward, switch to `standalone-runtime-dev`, `workbench-ui-dev`, or `trading-change-review` as appropriate.
5. When a confirmed incident required manual file/DB edits, CLI commands, or process termination to recover, explicitly flag the missing in-UI recovery path as a follow-up usability/safety gap.
