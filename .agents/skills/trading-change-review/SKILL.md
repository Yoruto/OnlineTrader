---
name: trading-change-review
description: Review diffs, PRs, commits, or external audit feedback on OnlineTrader trading execution, risk, runtime, SDK adapter, contract identity, or configuration changes. Enforces regression-aware git-history checks, live trading safety invariants, and disciplined review triage.
---

# Trading Change & Regression-Aware Review

Start with [AGENTS.md](../../../AGENTS.md), [architecture.md](../../../docs/architecture.md), [runtime.md](../../../docs/runtime.md), and [strategy.md](../../../docs/strategy.md). Check [storage.md](../../../docs/storage.md) or [workbench.md](../../../docs/workbench.md) when changes touch persistence, exports, or UI command contracts.

## Phase 1: Regression-aware history check (mandatory first step)

Before evaluating any diff or applying a fix on core modules (`dsv_runtime/`, `dsv_storage/`, `runtime/`, `execution/`, `configuration/instrument_*.py`, `configuration/rollover.py`, `configuration/symbol_*.py`, `gateway/`):
1. Inspect recent commit history for each modified file (`git log -n 5 --oneline -- <path>` and `git show <sha> -- <path>` for relevant prior fixes).
2. Verify the change respects the **execution-path boundary** and does not regress path-appropriate invariants:
   - **Standalone Trading Runtime (default path)**:
     - Non-blocking tradability (`AGENTS.md` §3 #9): non-storage errors (`owner_tick.py`), clock warnings, single-contract issues, or reconciliation uncertainties must not globally disarm or block healthy contracts;
     - Strict binary attribution (`AGENTS.md` §3 #10): `manual_inventory.py` / `manual_origins.py` / Workbench classify only local manual vs non-manual;
     - 8s short-TTL anti-duplicate (`_STANDALONE_UNCONFIRMED_TTL_SECONDS = 8.0`) auto-release + late native ack rebinding;
     - Cross-day `_roll_day()` auto-expiry of prior-day local children (`CROSS_DAY_ORDER_AUTO_EXPIRED`) while remaining `DISARMED`;
     - Single-round `CANCELLING_NON_STRATEGY_ORDERS` sequencing when actively cancelling a crossing non-manual order (preventing exchange self-trade rejects without `EXTERNAL_ORDER_PRICE_CONFLICT` deadlocks);
     - Unified contract identity parser (`instrument_identity.py`: `MAX_SYMBOLS = 64`, no offline month generation, exchange ownership, CZCE horizon, three-state catalog, CSV/XLSX expiry/horizon checks).
   - **Replacement / Legacy paths (isolated parity/maintenance only)**:
     - Preserve `sync_isolation`, `bucket_fingerprint`, external `CLOSETODAY` time + calendar proof, `EXTERNAL_ORDER_PRICE_CONFLICT`, single-live-thread probe (`RECONCILE_PROBE_TIMED_OUT_WAITING_EXIT`), and Scheme A `CROSS_DAY_MANUAL_REVIEW_REQUIRED` on those paths; never silently leak Legacy blockers into Standalone or strip them from Legacy.

## Phase 2: Live trading safety checklist (`L4 > L3 > L2 > L1`)

Check every modified path against OnlineTrader's non-negotiable safety boundaries:
1. **Single Owner / Single Sender / Single SQLite Writer**: Only `StandaloneDsvOwner` holds `DsvSdkAdapter` and writes the per-boot temporary `Journal` (deleted on exit; never handed off across boots). The only approved subprocess exceptions are the two isolated read-only CTP workers: `--ctp-md-worker` (`gateway/ctp_worker.py`, `MdApi` only, no `TraderApi`) and `--ctp-settlement-worker` (`gateway/ctp_settlement.py`, SimNow read-only `ReqQrySettlementInfo` only). Neither may place/cancel orders or access the control pipe / temporary `Journal`.
2. **Broker Authority & `DISARMED` Safety**: Broker account is sole authority; `DISARMED` performs zero auto-orders or auto-cancels. Never treat `position_known=False`, `None`, `False`, `NaN`, or `UNKNOWN` as `0` (forbid `quote.get('price') or 0` fallbacks).
3. **Order Lifecycle & Anti-Duplicate Reservation**: Verify `commit-before-send` precedes every SDK call; `SEND_POSSIBLE`/`UNKNOWN` retains max remaining reservation during Standalone's 8s short-TTL window (or until verified on Replacement/Legacy); `CancelPending` retains reservation until terminal; late broker updates never cause duplicate-fill over-closing.
4. **Market-Phase & Quote-Freshness Asymmetry**: `QUOTE_AGE` / `FEED_HEALTH_BLOCK` / `MARKET_FEED_<status>` (`FEED_ENTRY_BLOCKED_STATES` excludes `CLOCK_UNCERTAIN`) gate **new opens only**—never block protective exits, scheduled closes, or cancels. Preserve `BROKER_MARKET_PHASE` backoff and `AWAITING_FRESH_QUOTE` deferral semantics.
5. **Channel, Account & Revision Isolation**: Trading commands enter only via same-user Named Pipe / `CommandBus` (`_PipeHandleOwner`); `MANUAL_CLOSE*` requires `target_revision`; account switches and boot restarts cannot leak prior events or pending command responsibility.
6. **Module & Preview Isolation**: `optional/algo_execution/` has zero static imports from core, fails closed, and applies only to `ORDINARY_OPEN`. Optional CTP dual-feed fails closed to `TQ_ONLY`. Templates, CSV/XLSX imports, and `offset_calc` remain preview-only. `desktop/workbench_ui/*` never imports `WORKBENCH_SHELL_MODULES`.
7. **Concurrency & Exception Hygiene**: No unbounded waits or network I/O on GUI threads or while holding business locks; bounded Owner control-plane budgets (`25ms`/`15ms`); no fixed `sleep()` masking races; no silent `except` swallowing trading-critical errors.
8. **User-Recoverable Error Handling**: When a diff adds or modifies a user-facing error/warning for an actionable fault, verify the UI offers a real, safe recovery path (no dead ends requiring manual JSON/SQLite edits, CLI commands, or Task Manager) without weakening Owner authority or `DISARMED` safety.
9. **Continuous Tradability & Binary Attribution (`AGENTS.md` §3 #9–#10)**: Verify Standalone changes do not re-introduce trading blockers for reconciliation/attribution/clock uncertainties when account, market, and strategy are healthy, and do not re-introduce >2 order/position attribution buckets.

## Phase 3: Writing & receiving review feedback (anti-churn discipline)

- **Verify before accepting external review comments**: Check every claim against actual source, callers, and `git log` history. Push back with concrete code/commit evidence if a suggestion is a false positive, breaks a prior fix, or introduces unnecessary abstraction.
- **Classify findings strictly**: Separate **Blocking** (trading safety, correctness, regression), **Important** (concurrency, contract, boundary), and **Non-blocking** (clarity/style). Never mix formatting or unrelated refactoring into core trading fixes.
- **Doc-code conflicts**: If code conflicts with docs, report `CONFLICT / NEEDS_REVIEW` immediately—never mask defects by editing docs.
- **Verification boundary**: For routine reviews/edits, run only `.\.venv\Scripts\python.exe -X utf8 -m compileall -q src tests qa` and optionally read-only `.\.venv\Scripts\python.exe -X utf8 scripts\static_gate.py`. Never run tests, connect to broker accounts, or build packages without explicit authorization.
