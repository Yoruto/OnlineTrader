---
name: dsv-parity-review
description: Develop or review OnlineTrader DSV parity, Standalone strategy execution, ExplicitOrderController, DsvSdkAdapter, Journal, or isolated frozen-DSV / recorded-market replay work. Excludes ordinary Standalone Runtime UI and Legacy maintenance.
---

# DSV Parity Review

Start with the repository [AGENTS.md](../../../AGENTS.md), [strategy.md](../../../docs/strategy.md), [runtime.md](../../../docs/runtime.md), and [dsv-confirmation-20261109.json](../../../docs/specs/dsv-confirmation-20261109.json). Read [testing.md](../../../docs/testing.md) when preparing isolated replay, scenario engine runs, or parity verification.

## Current boundaries

- Standalone uses `DsvSession`, `ExplicitOrderController`, `order_risk.py`, `execution_planner.py`, `Journal`, and `DsvSdkAdapter`; compare behavior against verified frozen inputs and approved differences.
- Feed both implementations the same configuration, ticks, position snapshots, and ordered native facts. Trace the first differing round through `wait_update`, strategy target, SDK API call, and outbound packet.
- Keep `online_trader.dsv_core` free of SDK, UI, I/O, system clock, and Legacy-owner dependencies (verified by `scripts/static_gate.py` and `qa/check.py`).
- Preserve per-child `commit-before-send` evidence and conservative `UNKNOWN` reservation. An exception from inside native `insert_order` is not proof that nothing was sent.
- QA fixtures (`qa/dsv_parity/`, `qa/fixtures/market/recorded/` in `MARKET_REPLAY_FIXTURE/1` format) and `qa/scenario_engine/` (`sdk_bridge.py`, `runner.py`, `shrinker.py`) remain strictly isolated; they cannot become an online production input.

## User-approved differences

Only apply explicitly approved behavioral differences documented in [strategy.md](../../../docs/strategy.md):
1. **Slow Partial Fill (2026-11-15)**: Keep OnlineTrader's fill-by-fill reconciliation on recorded rounds (does not approve unrelated restart or month-stop deviations).
2. **Auction Filter & `no_open_after_open` (2026-11-26)**: `participate_auction=False` blocks auction windows only (not continuous trading first minute `09:00`/`21:00`), and `no_open_after_open` defaults to `False` in Standalone/configuration while leaving frozen baseline `resources/dsv-baseline-20261109.json` and Legacy untouched.

## Workflow

1. Identify the Standalone behavior under comparison and record the applicable frozen fixture or `MARKET_REPLAY_FIXTURE/1` recording.
2. Locate the first differing round (or minimize via `qa/scenario_engine/shrinker.py` when authorized) before changing strategy or order behavior.
3. Separate strategy target, prepared child, SDK call, native order, fill, and protection evidence.
4. Keep `dsv_core` pure; ensure morning gap protection (`morning_open_price`, `night_had_open_fill`), open volume bounds (`open_min/max_limit_order_volume`), and `open_limit` checks remain consistent across `dsv_core`, `dsv_runtime`, and `startup_inference.py`.
5. After routine changes, run only compilation (`.\.venv\Scripts\python.exe -X utf8 -m compileall -q src tests qa`, and optionally read-only `.\.venv\Scripts\python.exe -X utf8 scripts\static_gate.py`). AST discovery automatically includes new test methods and modules in `FullOffline`; update `qa/test_manifest.json` only when a module needs explicit tier, profile, platform, or requirements settings. Replays, tests, SDK connections, orders, and packaging require explicit authorization for the current task.

If a required DSV meaning is unresolved or conflicts with docs, report `CONFLICT / NEEDS_REVIEW` using source or observed evidence; do not infer it from Legacy code or mask defects by editing docs.
