# 配置、账户与持久化

本文定义 OnlineTrader 各类数据的唯一权威来源、写入者、生命周期与重建规则。

---

## 1. 数据权威矩阵

| 数据/状态 | 唯一权威与写入者 | 生命周期 | 重建与隔离规则 |
| --- | --- | --- | --- |
| **持仓、今昨仓桶、活动委托、成交、资金** | 期货账户（柜台）；Runtime 单向同步（`DsvSdkAdapter._capture_account_positions()` 统一抓取） | 每次 boot 与重连全量刷新 | 覆盖账户内全部合约；其他电脑可独立使用同一账户，不使用账号级本地锁互斥 |
| **当前执行事实、子单与在途占量** | 当前 boot 临时执行库（`dsv_storage/journal.py`，单写者） | 仅当前 boot 存活，退出即删除 | 严禁跨 boot 交接；Standalone 下未确认子单保留 8 秒防重窗口后由实时柜台快照自动释放；历史遗留 `ledger.db` 只读，绝不阻塞启动；采用 WAL + `synchronous=NORMAL`：保留事务原子性与 commit-before-send 顺序，但**不承诺突然断电时最后若干次提交可读回**（下一 Boot 不读取旧 Journal，以柜台事实新建策略目标并重建已确认成交支持的当日统计）；只接受全新建库（v2→v3 时间 Schema 激活），不再升级旧 v1 库 |
| **本机人工委托来源** | `dsv_storage/manual_origins.py`（`ManualOrderOrigins`），Standalone Owner 写入 `%LOCALAPPDATA%\OnlineTrader\manual-origins-v1-<sha256(MachineGuid)[:24]>.db` | 仅保留当前交易日，首次成功写入时清理本账户及提供方早于当前交易日的记录 | 遵循二元归属原则：仅按精确原生订单 ID 匹配**本机当日明确记录的人工操作**（不做 `exchange_order_id` 别名恢复或猜测），无法证明的委托/成交/持仓一律按非人工处理。采用“内存先登记、有界后台队列异步落盘（`maxsize=256`）+ SQLite（WAL + `synchronous=NORMAL`）尽力持久化”：先写入内存立即生效，再由单 daemon 写线程串行落盘，**绝不阻塞 `sdk_adapter.send()` 发单热路径**；SQLite 文件损坏时自动改名隔离并重建避免死胡同，锁定、队列满或路径不可用时不弹窗、**绝不篡改 `account_positions_complete` 或阻断 SDK 报单**（保留 `MachineGuid`→主机名回退，并由异步写失败/队列满回调真实触发限频诊断 `MANUAL_ORIGIN_RECORD_DEGRADED`）；因采用 WAL + `synchronous=NORMAL` 与异步尽力落盘，**整机突然断电或进程异常强退时可能丢失最近一次人工来源记录，重启后无持久化证据一律按非人工处理** |
| **Runtime 实例注册表** | `<runtime-root>/runtime-instance.json`（`runtime/instance_registry.py`） | 随 Owner 进程存活与退出清理 | 记录 `pid`、`process_started_ns`、`boot_id`、`startup_phase` 等运行身份，配合 `runtime/process_identity.py`（Win32 `GetProcessTimes` + `WaitForSingleObject`）做防 PID 复用的存活探测与退出等待；`RuntimeLock` 仅负责防双开 |
| **历史成交与账户收益缓存** | `account-history.db`（Schema v2，缓存 T-1 及以前官方结算单，并支持本机当日已确认成交的异步保底落盘；Workbench 后台单写者 `BrokerHistoryWriter` + `AccountHistorySyncWorker` 写入，Owner 不写入） | 本机跨 boot 持久 | 仅用于辅助展示、历史统计与只读报表导出（`runtime/account_cache.py` 与 `runtime/export.py` 以 `?mode=ro` + `PRAGMA query_only=ON` 读取），**绝不作为下单、持仓或启动推算权威**。SimNow 全量同步最多回溯最近 365 个自然日内已结束交易日；TQKQ 历史结算单标记 `UNAVAILABLE`，超出可查询范围或通道不可用的数据不能保证重建。当日成交可通过「同步今日成交」（手动按钮与日盘收盘定时同步共用同一接口）及本机开/平仓成交回调异步写入 `historical_trades`（`source_name='LIVE_TRADE_SYNC'`，绝不覆盖已有官方结算单，且仅写入已确认交易日的成交、不虚构日期）；后续官方结算单到达时按交易日原子替换升级为 `官方结算单`。当日资金/持仓/委托仍由实时柜台视图展示，不维护 `broker_snapshots`/`observed_orders`/`history_coverage`。当前 Schema v2 缓存只保存成交、持仓、资金及同步状态，不保存历史委托。表主键：`historical_trades(trading_day, contract_id, direction, offset, trade_id)`、`historical_positions(trading_day, contract_id)`、`historical_funds(trading_day)`、`history_sync_status(trading_day, category)`。SimNow 通道通过独立只读子进程（`gateway/ctp_settlement.py` / `--ctp-settlement-worker`，遵守 1 req/s 限流、单日结算单一次解析三类复用）按权威交易日历同步已结束交易日（不使用周一至周五推算）；`TQKQ` 诚实标记 `UNAVAILABLE`。仅接受 Schema v2 缓存；Schema v1 不自动迁移。升级前必须按 [交付与受管更新说明](delivery.md#2-发布与受管更新流程) 备份并移出旧缓存，再由新版本创建 v2 缓存；不保留 v1→v2 自动迁移或 `.pre-v2.bak` 委托归档兜底。SimNow 返回的结算日期缺失时标记 `FAILED`；明确返回其他交易日时标记 `COMPLETE_EMPTY`，两种情况均保留该请求日上次成功缓存。存量 Schema v2 库在写者启动时自动补齐可空的 `historical_trades.commission REAL` 列；工作台用 `—` 显示缺失手续费，用 `0.00` 显示零手续费。 |
| **合约目录缓存（品种编辑辅助）** | `<runtime-root>/cache/contract-catalog.json`（`ONLINE_TRADER_CONTRACT_CATALOG_CACHE/1`，`configuration/contract_catalog_cache.py`） | 最近一次成功联网读取的在市合约代码，跨 boot 持久 | 仅含公开合约代码（无凭据或账户事实）；原子写入，加载时重新剔除已过期合约，损坏/缺失/全过期视为不存在并由下次成功读取重建；仅作编辑联想辅助，**不是交易或合约元数据权威** |
| **配置默认值、用户覆盖与凭证** | `OnlineTrader-defaults.json`、`OnlineTrader-parameters.json`、`OnlineTrader-overrides.json`、`runtime.json`；统一 `CredentialProvider` 协议（常规安装版 `WindowsVault` / 便携版显式明文 `PlaintextCredentialProvider` 读自 `private/OnlineTrader-defaults.json`） | 随交付与用户编辑持久保留 | 便携目录使用相对路径与显式明文凭证文件以支持目录拷贝迁移，更新时保留根目录既有配置；所有凭证后端脱敏 `__repr__`，严禁进入受管更新载荷（`ONLINE_TRADER_UPDATE_PAYLOAD/1`）、日志、IPC 或诊断报告 |
| **可选算法执行配置** | `<runtime-root>/algo-execution.json`（`ONLINE_TRADER_ALGO_EXECUTION/1`） | 本机随用户编辑持久保留 | 默认关闭；非法配置或包缺失时 fail-closed 退回原生执行；严禁包含于受管更新载荷中 |
| **可选双行情源配置与有界录制** | `<runtime-root>/market-data.json`（`ONLINE_TRADER_MARKET_DATA/1`）与 `<runtime-root>/diagnostics/dual-feed-recordings/dual-feed-*.jsonl` | 本机可选配置与有界非权威旁路数据 | 默认 `TQ_ONLY`；非法配置或缺少 `openctp-ctp` 时 fail-closed 退回仅天勤权威；录制默认关闭，配额上限 `8 MiB/文件`、`64 MiB/总计`、`8 文件`、`14400 秒`、`2048 缓冲`；严禁包含于受管更新载荷中，绝非交易或恢复权威 |
| **页面草稿与未决命令** | Workbench 进程内存（`CommandBus`） | 仅当前 UI 进程存活 | 不落盘 `QSettings`/注册表，重启后丢弃 |

---

历史同步按交易日等待写线程确认。写入失败或等待超时时，工作台按日期与类别展示失败原因；该回报只用于历史展示，不参与 Owner 交易权限判断。

## 2. 废弃的旧持久化与控制文件

以下历史文件在 Standalone Trading Runtime 中**一律忽略**，不得作为新交付或启动依赖：
- `runtime-control.json`
- `private/operators.json`
- 任何 watchdog、自动调度配置或跨机/跨 boot `handoff` 文件

---

## 3. 外部对账单核对与受限费用登记

- **对账单比较**：完全只读，不修改任何账本、成交价量或保护状态。
- **费用登记受限边界**：仅允许在既有的 `ONLINE_SIM` / 开发账本中，且同时满足**执行 Owner 已关闭、所有自有周期已平仓/结案、所有委托均为数量一致的终态事实**时，在单一原始写者事务内追加对账单费用与持久回执。
- 登记操作严禁改写成交价量或保护计划，且保持开仓权限为 `DISARMED`。单独的 CSV 导出或预览不构成登记授权。
