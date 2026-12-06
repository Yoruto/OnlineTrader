---
name: release-and-delivery
description: Build, verify, package, or publish OnlineTrader RuntimeConfigured portable bundles, test-only portable builds, or ONLINE_TRADER_UPDATE_PAYLOAD/1 managed update releases on GitLab / JiHuLab.
---

# OnlineTrader Packaging, Release & Managed Update

Read [AGENTS.md](../../../AGENTS.md) §4–§5 and [delivery.md](../../../docs/delivery.md) before executing any packaging or release step.

## Mandatory pre-flight gates

1. **Explicit Authorization**: Never run builds, tests, or publish releases without explicit authorization for the current session/task.
2. **Pre-Build Full Test Confirmation**: Before every approved packaging build, explicitly ask the user whether to run the full test suite (`$env:PYTHONPATH='src'; .\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -v`):
   - If approved: run full tests pre-build and independent functional verification post-build.
   - If declined: skip tests, explicitly mark delivery notes as **未测试** with omitted items listed, and never claim test/acceptance pass. Still perform artifact integrity, config verification, and SHA-256 checks.
3. **Local Credentials (`.local/`)**: Look up JiHuLab release tokens, read-only update tokens, and sim accounts under repo-root `.local/` (gitignored). Never commit `.local/`, never print plaintext secrets, and never bundle `.local/` into artifacts.
4. **Silver (`ag`) Contract Rule**: Silver main/month contracts are allowed in official deliveries with the same validation rules as other symbols; never halt delivery merely for silver presence and never add/remove/replace silver contracts without confirmation.

## Artifact types & scripts

| Artifact | Entry Script | Key Rules |
| --- | --- | --- |
| **Full Private Delivery (`RuntimeConfigured`)** | `scripts/build-portable.ps1 -DeliveryMode RuntimeConfigured -DeliveryConfigDirectory <dir>` | Runs `release_preflight.py` + `freeze-portable.ps1 -BuildMode ReleaseClean`. Must include confirmed `runtime.json`, `OnlineTrader-defaults.json`, `OnlineTrader-parameters.json` (`no_open_after_open: false`), enabled `private/diagnostics-upload.json` (`configure_diagnostics_upload.py`), and update source flags (`-UpdateHost`, `-UpdateProjectId`, `-UpdateChannel`, `-UpdateReadTokenFile`). |
| **Test-Only Portable (`TEST-ONLY`)** | `scripts/build-test-portable.ps1` | Uses `CachedTest` mode (`-CleanCache` supported); outputs explicit `TEST-ONLY` directory (no release ZIP). |
| **Managed Update Payload (`ONLINE_TRADER_UPDATE_PAYLOAD/1`)** | `scripts/build-update-payload.ps1` (or `portable_delivery.py --update-payload`) | Program binary + `update-payload.json` (`standalone: false, requires_managed_root: true`) ONLY. **Strictly forbid** `runtime/`, `OnlineTrader-defaults.json`, `OnlineTrader-parameters.json`, `OnlineTrader-overrides.json`, `algo-execution.json`, `market-data.json`, `update-source.json`, `active.json`, `OnlineTrader.ini`. |
| **Bundle Security Scan** | `scripts/portable_delivery.py:scan_bundle_security()` | Blocks `.local`, `.git`, `.venv`, `.agents`, `*.token`, `.env*`, and rejects `update-source.json` `read_token` matching `.local/jihulab-release.token` or `.local/jihulab-owner.token`. |
| **Optional Algo Flag** | `-IncludeAlgoExecution` on any build script | Excluded by default; opt-in only. Verify `include_algo_execution` in `base-build-manifest.json`. |
| **Optional CTP Extra (`ctp-md`)** | `pyproject.toml` `[project.optional-dependencies] ctp-md` (`openctp-ctp==6.7.11.0`) | `release/entry.py` dispatches both frozen read-only CTP workers (`--ctp-md-worker` for dual-feed shadow quotes and `--ctp-settlement-worker` for SimNow 5-day settlement history); if `openctp-ctp` is absent, dual-feed fails closed to `TQ_ONLY` and settlement sync degrades gracefully. |
| **Static Preflight Gate** | `scripts/static_gate.py` / `qa/check.py` | Read-only static gate checks compileall, forbidden imports, `dsv_core` purity, silent `except` handlers, and `ruff check --no-fix`. |
| **GitLab / JiHuLab Publish** | `scripts/publish_gitlab_update.py` | Dry-run validates archive/SHA-256/extraction locally; add `--publish` only when authorized. Never place write tokens in `update-source.json`. |

## Mandatory post-build inspection

Before handing off any artifact:
1. Inspect the actual ZIP archive member list (or isolated install directory) to confirm required configs are present (for `RuntimeConfigured`) or forbidden user configs are absent (for `UpdatePayload`).
2. Verify startup config readability via the actual user entry (`OnlineTrader.exe`), plus `runtime run` and `--runtime-pipe` ops entries when applicable.
3. Record version, full Git candidate SHA, artifact `SHA-256`, and sanitized config verification results (omit passwords/tokens). Stop delivery if any check fails.
