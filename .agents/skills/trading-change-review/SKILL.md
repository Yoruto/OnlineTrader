---
name: trading-change-review
description: Review diffs, PRs, commits, or external audit feedback on OnlineTrader trading execution, risk, runtime, SDK adapter, contract identity, or configuration changes. Enforces subtraction-first design review, original DSV baseline priority, regression-aware git-history checks, and live trading safety invariants.
---

# Trading Change & Subtraction-First Review

Start with [AGENTS.md](../../../AGENTS.md), [architecture.md](../../../docs/architecture.md), [runtime.md](../../../docs/runtime.md), and [strategy.md](../../../docs/strategy.md). Check [storage.md](../../../docs/storage.md) or [workbench.md](../../../docs/workbench.md) when changes touch persistence, exports, or UI command contracts.

## Phase 0: Subtraction-first & Original-DSV-baseline lens (default review direction)

By default, do **not** add new state machines, safety gates, recovery dialogs, or redundant checks. Prefer removing, merging, simplifying, or reverting to original DSV behavior:
1. **Original DSV Baseline First**: Any deviation from verified original DSV behavior must justify itself by at least one of: confirmed real trading defect, explicit user requirement, measurable stability/performance improvement, lower maintenance cost, or OnlineTrader product requirement.
2. **Minimal Necessary Complexity**: Between equivalent designs, prefer fewer states, shorter paths, fewer dependencies, less persistence, simpler recovery, and fewer user clicks.
3. **Continuous Tradability & Minimal User Operations**: Auxiliary module faults (manual origins SQLite, history cache/sync, diagnostics, projection, auxiliary market feed, optional algo) must never block core trading. Auto-handle internal anomalies in Runtime rather than adding buttons/modals.
4. **Uniform Review Classification** (default `KEEP`; never force changes on mature stable modules):
   `KEEP` | `DELETE` | `MERGE` | `SIMPLIFY` | `REVERT` | `OPTIONAL` | `VERIFY`.

## Phase 1: Regression-aware history check (mandatory first step)

Before evaluating any diff or applying a fix on core modules (`dsv_runtime/`, `dsv_storage/`, `runtime/`, `execution/`, `configuration/instrument_*.py`, `configuration/rollover.py`, `configuration/symbol_*.py`, `gateway/`):
1. Inspect recent commit history for each modified file (`git log -n 5 --oneline -- <path>` and `git show <sha> -- <path>` for relevant prior fixes).
2. Verify the change preserves **Standalone Trading Runtime** (the sole production runtime; Legacy/Replacement production runtimes are retired) invariants:
   - **Non-blocking tradability (`AGENTS.md` §3 #9)**: non-storage errors (`owner_tick.py`), NTP/clock warnings, single-contract issues, or reconciliation uncertainties must not globally disarm or block healthy contracts;
   - **Strict binary attribution (`AGENTS.md` §3 #10)**: `manual_inventory.py` / `manual_origins.py` / Workbench classify only local manual vs non-manual (`ManualOrderOrigins` loads once per day, writes best-effort, never blocks trading);
   - **Minimal 3+1 authorization & `NOT_STARTED` iron law**: `NOT_STARTED` (cold start & post-rollover) performs **zero** automatic opens, **zero** automatic closes, and **zero** automatic cancels; `TRADING` converges Actual -> Target uniformly; `USER_STOPPED` stops opens & convergence while keeping active protective exits; `MAINTENANCE` drains safely;
   - **4-layer order model & 8s short-TTL anti-duplicate (`_STANDALONE_UNCONFIRMED_TTL_SECONDS = 8.0`)**: releases unconfirmed orders via `local_ttl_expiry` (never forging `DEFINITELY_NOT_SENT`), applies 60s OPEN TTL cooldown + 8s REDUCE manual-bucket hold, and re-binds late native `ORDER`/`TRADE` acks cleanly without `E_DSV_NATIVE_FACT`;
   - **Single-round `CANCELLING_NON_STRATEGY_ORDERS` sequencing** when actively cancelling a crossing non-manual order (no `EXTERNAL_ORDER_PRICE_CONFLICT` deadlocks);
   - **Unified contract identity parser** (`instrument_identity.py`: `MAX_SYMBOLS = 64`, no offline month generation, exchange ownership, CZCE horizon, three-state catalog, CSV/XLSX expiry/horizon checks).

## Phase 2: Live trading safety checklist (`L4 > L3 > L2 > L1`)

Check every modified path against OnlineTrader's non-negotiable safety boundaries:
1. **Single Owner / Single Sender / Single SQLite Writer**: Only `StandaloneDsvOwner` holds `DsvSdkAdapter` and writes the per-boot temporary `Journal` (deleted on exit; never handed off across boots). The only approved subprocess exceptions are the two isolated read-only CTP workers: `--ctp-md-worker` (`gateway/ctp_worker.py`, `MdApi` only, no `TraderApi`) and `--ctp-settlement-worker` (`gateway/ctp_settlement.py`, SimNow read-only `ReqQrySettlementInfo` only). Neither may place/cancel orders or access the control pipe / temporary `Journal`.
2. **Broker Authority & `NOT_STARTED` Safety**: Broker account is sole authority; `NOT_STARTED` performs zero auto-orders, auto-closes, or auto-cancels. Never treat `position_known=False`, `None`, `False`, `NaN`, or `UNKNOWN` as `0` (forbid `quote.get('price') or 0` fallbacks). Never guess `CLOSETODAY` vs `CLOSE` on SHFE/INE when `position_buckets_inconsistent` is True.
3. **Order Lifecycle & Anti-Duplicate Reservation**: Verify `commit-before-send` precedes every SDK call; `SEND_POSSIBLE`/`UNKNOWN` retains max remaining reservation during Standalone's 8s short-TTL window; `CancelPending` retains reservation until terminal (with periodic recovery probes and no permanent 12-attempt stop); late broker updates never cause duplicate-fill over-closing.
4. **Market-Phase & Quote-Freshness Asymmetry**: `QUOTE_AGE` and `FEED_ENTRY_BLOCKED_STATES` (`RECONNECTING`, `RESYNCHRONIZING`) gate **new opens only**—never block protective exits, scheduled closes, or cancels. `OPEN` broker phase rejections (`open_only=True`) never close `can_close`/`can_cancel`. Without NTP (`CLOCK_UNVERIFIED`), `QUOTE_LEADS_LOCAL_UTC` remains usable.
5. **Channel, Account & Revision Isolation**: Trading commands enter only via same-user Named Pipe / `CommandBus` (`_PipeHandleOwner`); `MANUAL_CLOSE*` requires `target_revision`; account switches and boot restarts cannot leak prior events or pending command responsibility.
6. **Module & Preview Isolation**: `optional/algo_execution/` has zero static imports from core, fails closed, and applies only to `ORDINARY_OPEN`. Optional CTP dual-feed fails closed to `TQ_ONLY`. Templates, CSV/XLSX imports, and `offset_calc` remain preview-only. `desktop/workbench_ui/*` never imports `WORKBENCH_SHELL_MODULES`.
7. **Concurrency & Exception Hygiene**: No unbounded waits or network I/O on GUI threads or while holding business locks; bounded Owner control-plane budgets (`25ms`/`15ms`); no fixed `sleep()` masking races; no silent `except` swallowing trading-critical errors.
8. **User-Recoverable Error Handling**: When a diff adds or modifies a user-facing error/warning for an actionable fault, verify the UI offers a real, safe recovery path (no dead ends requiring manual JSON/SQLite edits, CLI commands, or Task Manager) without weakening Owner authority or `NOT_STARTED` safety.

## Phase 3: Writing & receiving review feedback (anti-churn discipline)

- **Verify before accepting external review comments**: Check every claim against actual source, callers, and `git log` history. Push back with concrete code/commit evidence if a suggestion is a false positive, breaks a prior fix, or introduces unnecessary abstraction.
- **Classify findings strictly**: Separate **Blocking** (trading safety, correctness, regression), **Important** (concurrency, contract, boundary), and **Non-blocking** (clarity/style). Never mix formatting or unrelated refactoring into core trading fixes.
- **Doc-code conflicts**: If code conflicts with docs, report `CONFLICT / NEEDS_REVIEW` immediately—never mask defects by editing docs.
- **Verification boundary**: For routine reviews/edits, run only `.\.venv\Scripts\python.exe -X utf8 -m compileall -q src tests qa` and optionally read-only `.\.venv\Scripts\python.exe -X utf8 scripts\static_gate.py`. Never run tests, connect to broker accounts, or build packages without explicit authorization.
