---
name: offline-qa-and-invariants
description: Design, update, or run (when explicitly authorized) OnlineTrader offline unit tests, execution-invariant tests, fake-market / recorded-market scenario tests (qa/scenario_engine, generate_fake_30min.py), test profiles (scripts/test.ps1), test registry sync, and evidence-backed verification reports.
---

# Offline QA, Execution Invariants & Evidence Verification

Start with [AGENTS.md](../../../AGENTS.md) §4–§5, [testing.md](../../../docs/testing.md), and [runtime.md](../../../docs/runtime.md). For frozen-DSV parity or Replacement-vs-DSV diffing, also load `dsv-parity-review`.

## Mandatory authorization & evidence discipline

1. **Explicit Authorization Gate**: Never add, modify, delete, or run any unit/E2E/replay tests without explicit authorization for the current task/session.
   - Without test authorization, routine source edits allow **only**:
     - `.\.venv\Scripts\python.exe -X utf8 -m compileall -q src tests qa`
     - optional read-only `.\.venv\Scripts\python.exe -X utf8 scripts\static_gate.py`
2. **Evidence Before Claims**: Never claim tests pass, bugs are verified fixed, or acceptance is complete without live command output from the current commit.
3. **Strict Scope Separation & Reporting**: Always separate offline simulation, sim-broker (`TqKq`/`SimNow`), and frozen-package results—never represent offline passes as live-broker or packaged-artifact passes. Every verification report must state:
   - full candidate Git `SHA`,
   - exact command, profile, or fixture run,
   - runtime environment,
   - explicit `PASS / FAIL / SKIP / NOT_RUN` counts (mark uninspected external reports as `REPORTED`).

## Profile & tooling selection (when authorized)

- **Static & Spec Guard**: `.\.venv\Scripts\python.exe -X utf8 scripts\static_gate.py --require-ruff` and `.\.venv\Scripts\python.exe -X utf8 qa\check.py` (validates forbidden imports, `dsv_core` purity, core silent `except`, Ruff lint, and `spec-source.json` / `resources/` SHA-256).
- **Layered Offline Profiles** (`.\scripts\test.ps1 -Profile <Name>`, emits `ONLINE_TRADER_EVIDENCE_BUNDLE/1` under `output/tests/<run_id>/evidence-index.json`; supports `-ListOnly`, `-ShowIds`):
  - `Unit` (pure `T1`, zero PySide6/subprocess) / `Quick` / `Trading` / `Runtime` / `FullOffline`
  - `SmokeE2E` / `TradingE2E` / `TradingExtended` / `DesktopE2E` / `FaultE2E` / `StatefulE2E` / `SimAll` / `ReleaseGate`
  - `LivePreflight` remains fail-closed `NOT_RUN` unless `-AuthorizeLive` is explicitly approved (AST check only; never connects to broker).
- **Full `unittest` Discovery**: `$env:PYTHONPATH = 'src'; .\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -v`.
- **Mandatory Registry Sync**: Whenever adding, renaming, or removing any `unittest` method or module, run:
  ```powershell
  .\.venv\Scripts\python.exe -X utf8 qa\test_registry.py --refresh
  .\.venv\Scripts\python.exe -X utf8 qa\test_registry.py
  ```

## Offline isolation & invariant-first test design

1. **Zero Network & Zero Production Contamination**: Offline tests and fixtures must never access live TqSdk, CTP, or GitLab endpoints and must contain no credentials. QA injection ports (`FakeBroker`, `FakeMarket`, `VirtualClock`) must stay strictly isolated from online production paths.
2. **Standard-Library Invariant / Property Testing**: Prefer invariant-driven and deterministic seeded state-machine tests using standard-library `unittest` + `random.Random(seed)` (`tests/test_order_execution_invariants.py`, `StatefulE2E`, `qa/scenario_engine/shrinker.py`). Do **not** add third-party test packages (e.g., `hypothesis`) without explicit user approval.
3. **Core Execution Invariants to Enforce**:
   - Terminal orders are never revived by late broker updates; `broker_presence_observed` vetoes negative reconciliation within the boot.
   - Duplicate/late/partial fills never cause over-closing; SHFE/INE today/history close budgets and external `CLOSETODAY` proofs remain exact.
   - `UNKNOWN`/`SEND_POSSIBLE`, `CancelPending`, and exhausted cancel retries retain max remaining reservation; only eligible (`ALIVE`, non-`sync_missing`, non-`SEND_POSSIBLE`) in-flight cancels count toward `cancel_coverage_qty`.
   - `DISARMED` emits zero automatic orders and zero automatic cancels (fact sync and Plan B preview only).
   - `QUOTE_AGE` and `FEED_HEALTH_BLOCK` block new opens while allowing eligible protective exits and cancels (still subject to normal Owner permission, fact, and market-phase checks).
   - `CROSS_DAY_MANUAL_REVIEW_REQUIRED` globally blocks new opens while preserving existing protection obligations and eligible risk-reducing cancels (subject to normal Owner checks).
   - Reverse external orders crossing protective/detached reduce prices trigger `EXTERNAL_ORDER_PRICE_CONFLICT`.
   - Account switches, boot restarts, and config reloads preserve isolation and contract expiry/CZCE horizon semantics.
4. **Fake & Recorded Market Scenarios**:
   - Synthetic 30-minute edge cases (gaps, halts, limit-up/down, stale/out-of-order ticks, special session phases): `qa/market_data/generate_fake_30min.py` and `tests/test_dev51_special_cases.py`.
   - Recorded-market replay & fault injection (`MARKET_REPLAY_FIXTURE/1`): `qa/market_data/import_recording.py`, `qa/market_data/validate.py`, and `qa/scenario_engine/` (`runner.py`, `channel.py`, `matcher.py`, `shrinker.py`, `multiday.py`).
