---
name: algo-execution-dev
description: Develop or review the OnlineTrader optional algorithmic execution module (optional/algo_execution, execution/algorithm_port.py, algorithm_loader.py, algorithm_metrics.py, desktop/algo_execution_panel.py, Adaptive, TWAP).
---

# Optional Algorithmic Execution Development

Read [AGENTS.md](../../../AGENTS.md), [architecture.md](../../../docs/architecture.md), [runtime.md](../../../docs/runtime.md) §7, [workbench.md](../../../docs/workbench.md) §5, [delivery.md](../../../docs/delivery.md) §1, and [optional-algorithmic-execution.md](../../../docs/plans/optional-algorithmic-execution.md) before making changes.

## Hard isolation & safety boundaries

1. **Zero Static Core Dependency**: Core `src/online_trader/` must **never** statically import `online_trader_algo_execution`. All loading goes lazily through `execution/algorithm_loader.py:load_optional_algorithm_engine()` only when `enabled=True`.
2. **Fail-Closed & Default Disabled**: `<runtime-root>/algo-execution.json` (`ONLINE_TRADER_ALGO_EXECUTION/1`) defaults to `enabled=False`. Any missing package, `API_VERSION != 1`, invalid config, or engine exception must fail closed (`DISABLED`/`MISSING`/`INCOMPATIBLE`/`LOAD_ERROR`/`INVALID_DISABLED`) and fall back to native execution without blocking startup or trading.
3. **Ordinary Open Only**: `validate_execution_proposal()` in `execution/algorithm_port.py` is the final safety gate. `ALLOWED_ALGO_CATEGORIES = {'ORDINARY_OPEN'}` strictly forbids algo intervention on `ORDINARY_REDUCE`, `PROTECTIVE_EXIT`, `SCHEDULED_CLOSE`, `GAP_EXIT`, `MANUAL_CLOSE`, and `CONVERGENCE`.
4. **Core Final Validation**: Proposals must satisfy `plan_revision == target_revision`, `uncertain_qty == 0`, `not has_cancel_pending`, `allow_new_order and continuous_matching and quote_fresh`, exchange limits `[lower_limit, upper_limit]`, exact Decimal `tick_size` alignment (never guess `tick_size = 1`), and `strategy_price_cap`.
5. **Implemented vs Reserved Schedules**: Only `DIRECT` and `TWAP` are implemented (`IMPLEMENTED_QUANTITY_ALGORITHMS`). Keep `VWAP` and `POV` rejected by config validation and engine until their dedicated phases are approved and implemented.
6. **Clock, Sampling & Baseline Integrity**:
   - TWAP advances strictly on runtime-injected `active_elapsed_ms` during continuous fresh openable market time (`pause_plan_clock()` otherwise) so halts/auctions never cause catch-up bursts.
   - Velocity sampling (`record_tick`) must remain time-windowed (`price_velocity_window_ms`), version-gated (`quote_version`), bounded (`velocity_data_incomplete` on overflow), and reset on stale quotes, non-continuous phases, disconnects, day rollovers, or session/epoch changes.
   - Metrics (`algorithm_metrics.py`) fix `theory_reference_price` / `initial_opponent_price` at plan creation, subtract restart/plan `baseline_filled_qty` and `baseline_entry_notional`, and return `None` (never `0`) when reference or `tick_size` is missing.
7. **Packaging Opt-In**: `optional/algo_execution/` is **excluded by default** in `release/OnlineTrader.spec` and all build scripts; include it only when `-IncludeAlgoExecution` (or `ONLINE_TRADER_INCLUDE_ALGO_EXECUTION=1`) is explicitly passed. Never bundle `algo-execution.json` inside `ONLINE_TRADER_UPDATE_PAYLOAD/1`.

## Verification workflow

- After routine edits, run only `.\.venv\Scripts\python.exe -X utf8 -m compileall -q src tests qa` (and `optional/algo_execution/src` if modified).
- Do not run `tests/test_algo_execution.py`, full unit suites, or builds without explicit user authorization.
