---
name: trading-change-review
description: Review diffs, PRs, commits, or external audit feedback on OnlineTrader trading execution, risk, runtime, SDK adapter, contract identity, or configuration changes. Enforces regression-aware git-history checks, live trading safety invariants, and disciplined review triage.
---

# Trading Change & Regression-Aware Review

Start with [AGENTS.md](../../../AGENTS.md), [architecture.md](../../../docs/architecture.md), [runtime.md](../../../docs/runtime.md), and [strategy.md](../../../docs/strategy.md). Check [storage.md](../../../docs/storage.md) or [workbench.md](../../../docs/workbench.md) when changes touch persistence, exports, or UI command contracts.

## Phase 1: Regression-aware history check (mandatory first step)

Before evaluating any diff or applying a fix on core modules (`dsv_runtime/`, `dsv_storage/`, `runtime/`, `execution/`, `configuration/instrument_*.py`, `configuration/rollover.py`, `configuration/symbol_*.py`, `gateway/`):
1. Inspect recent commit history for each modified file (`git log -n 5 --oneline -- <path>` and `git show <sha> -- <path>` for relevant prior fixes).
2. Explicitly verify the change does **not** weaken or revert previously repaired invariants, including:
   - `sync_isolation`, `bucket_fingerprint`, and external `CLOSETODAY` time + calendar proof;
   - `cancel_retry_eligible` / `cancel_coverage_qty` accounting (only `ALIVE`, non-`sync_missing`, non-`SEND_POSSIBLE` in-flight cancels cover excess);
   - `EXTERNAL_ORDER_PRICE_CONFLICT` guard against reverse external orders crossing protective/detached reduces;
   - Single-live-thread broker probe state machine (`RECONCILE_PROBE_TIMED_OUT_WAITING_EXIT`) and Scheme A cross-day recovery (`CROSS_DAY_MANUAL_REVIEW_REQUIRED`, global disarm, trade-first invalidation);
   - Unified contract identity parser (`instrument_identity.py`: no offline month generation, exchange ownership, CZCE horizon, three-state catalog, CSV/XLSX expiry/horizon checks).

## Phase 2: Live trading safety checklist (`L4 > L3 > L2 > L1`)

Check every modified path against OnlineTrader's non-negotiable safety boundaries:
1. **Single Owner / Single Sender / Single SQLite Writer**: Only `StandaloneDsvOwner` holds `DsvSdkAdapter` and writes the per-boot temporary `Journal` (deleted on exit; never handed off across boots). The only approved exception is the read-only CTP `MdApi` subprocess (`gateway/ctp_worker.py`).
2. **Broker Authority & `DISARMED` Safety**: Broker account is sole authority; `DISARMED` performs zero auto-orders or auto-cancels. Never treat `position_known=False`, `None`, `False`, `NaN`, or `UNKNOWN` as `0` (forbid `quote.get('price') or 0` fallbacks).
3. **Order Lifecycle & `UNKNOWN` Reservation**: Verify `commit-before-send` precedes every SDK call; `SEND_POSSIBLE`/`UNKNOWN`, `CancelPending`, and exhausted cancel retries retain max remaining reservation; `broker_presence_observed` permanently vetoes negative reconciliation within the boot; late broker updates never revive terminal orders or cause duplicate-fill over-closing.
4. **Market-Phase & Quote-Freshness Asymmetry**: `QUOTE_AGE` / `FEED_HEALTH_BLOCK` / `MARKET_FEED_<status>` gate **new opens only**—never block protective exits or cancels. Preserve `BROKER_MARKET_PHASE` backoff (per [runtime.md](../../../docs/runtime.md)) and `AWAITING_FRESH_QUOTE` deferral semantics.
5. **Channel, Account & Revision Isolation**: Trading commands enter only via same-user Named Pipe / `CommandBus`; `MANUAL_CLOSE*` requires `target_revision`; account switches and boot restarts cannot leak prior events or pending command responsibility.
6. **Module & Preview Isolation**: `optional/algo_execution/` has zero static imports from core, fails closed, and applies only to `ORDINARY_OPEN`. Optional CTP dual-feed fails closed to `TQ_ONLY`. Templates, CSV/XLSX imports, and `offset_calc` remain preview-only.
7. **Concurrency & Exception Hygiene**: No unbounded waits or network I/O on GUI threads or while holding business locks; no fixed `sleep()` masking races; no silent `except` swallowing trading-critical errors.
8. **User-Recoverable Error Handling**: When a diff adds or modifies a user-facing error/warning for an actionable fault, verify the UI offers a real, safe recovery path (no dead ends requiring manual JSON/SQLite edits, CLI commands, or Task Manager) without weakening Owner authority, `UNKNOWN` reservations, or `DISARMED` safety.
9. **Continuous Tradability & Binary Attribution (`AGENTS.md` §3 #9–#10)**: Check that changes do **not** introduce new trading blockers when account data, market data, and strategy are normal (reconciliation/position-matching/order-judgment problems must not block trading), and that order/execution/position handling strictly uses only two categories: **locally recorded manual operations** vs **non-manual operations (regardless of whether initiated by local strategy)**. Flag conflicts with legacy blocking or multi-category logic explicitly as `CONFLICT / NEEDS_REVIEW`.

## Phase 3: Writing & receiving review feedback (anti-churn discipline)

- **Verify before accepting external review comments**: Check every claim against actual source, callers, and `git log` history. Push back with concrete code/commit evidence if a suggestion is a false positive, breaks a prior fix, or introduces unnecessary abstraction.
- **Classify findings strictly**: Separate **Blocking** (trading safety, correctness, regression), **Important** (concurrency, contract, boundary), and **Non-blocking** (clarity/style). Never mix formatting or unrelated refactoring into core trading fixes.
- **Doc-code conflicts**: If code conflicts with docs, report `CONFLICT / NEEDS_REVIEW` immediately—never mask defects by editing docs.
- **Verification boundary**: For routine reviews/edits, run only `.\.venv\Scripts\python.exe -X utf8 -m compileall -q src tests qa` and optionally read-only `.\.venv\Scripts\python.exe -X utf8 scripts\static_gate.py`. Never run tests, connect to broker accounts, or build packages without explicit authorization.
