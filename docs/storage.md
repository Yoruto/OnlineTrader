# 配置、账户与持久化

本文定义 OnlineTrader 各类数据的唯一权威来源、写入者、生命周期与重建规则。

---

## 1. 数据权威矩阵

| 数据/状态 | 唯一权威与写入者 | 生命周期 | 重建与隔离规则 |
| --- | --- | --- | --- |
| **持仓、今昨仓桶、活动委托、成交、资金** | 期货账户（柜台）；Runtime 单向同步 | 每次 boot 与重连全量刷新 | 覆盖账户内全部合约；其他电脑可独立使用同一账户，不使用账号级本地锁互斥 |
| **当前执行事实、子单、`UNKNOWN` 占量** | 当前 boot 临时执行库（`Journal`，单写者） | 仅当前 boot 存活，退出即删除 | 严禁跨 boot 交接；历史遗留 `ledger.db` 只读，绝不阻塞启动 |
| **本机委托来源** | Standalone Owner 写入当前 Windows 用户 LocalAppData 下 OnlineTrader 目录中的 SQLite 来源库，文件名绑定 MachineGuid 的摘要 | 当日使用，每次登记清理本账户及提供方超过 31 天的记录 | 遵循二元归属原则：仅用于区分**本机记录的人工操作**与**非人工操作（无论是否由本机策略进行）**；以交易日、合约、方向、开平和原生订单关联柜台成交，仅凭命令或来源记录不增加保留量 |
| **历史成交与账户收益缓存** | `account-history.db`（单一写者 `BrokerHistoryWriter` + 单并发后台同步 Worker `AccountHistorySyncWorker`） | 本机跨 boot 持久 | 仅用于辅助展示、历史统计与只读报表导出（`runtime/account_cache.py` 与 `runtime/export.py` 强制统一 WAL checkpoint 一致性并以 `?mode=ro` + `PRAGMA query_only=ON` 读取），可从柜台重建，**不是下单或持仓权威**。所有写入（实时快照、历史回溯表 `historical_trades`/`historical_positions`/`historical_funds`、按类型同步状态 `history_sync_status` 与仅变化落盘的被动委托表 `observed_orders`）均经单一 `BrokerHistoryWriter` 串行落盘；SimNow 通道通过独立只读子进程（`gateway/ctp_settlement.py` / `--ctp-settlement-worker`，仅 `ReqAuthenticate`/`ReqUserLogin`/`ReqQrySettlementInfo`，无下单/撤单权限）按交易日历尝试最近 5 个交易日结算单回溯；天勤快期模拟（`TQKQ`）因 SDK 无跨日结算单接口而诚实标记 `UNAVAILABLE`，不拿实时快照冒充历史。 |
| **合约目录缓存（品种编辑辅助）** | `<runtime-root>/cache/contract-catalog.json`（`ONLINE_TRADER_CONTRACT_CATALOG_CACHE/1`，`configuration/contract_catalog_cache.py`） | 最近一次成功联网读取的在市合约代码，本机跨 boot 持久 | 仅含公开合约代码（无凭据或账户事实）；原子写入，加载时重新剔除已过期合约，损坏/缺失/全过期视为不存在并由下一次成功读取重建；仅用于联网读取缓慢或失败时给品种编辑器提供联想，**不是交易或合约元数据权威**，启动合约校验仍以联网元数据为准 |
| **配置默认值、用户覆盖与凭证** | `OnlineTrader-defaults.json`、`OnlineTrader-parameters.json`、`OnlineTrader-overrides.json`、`runtime.json`；统一 `CredentialProvider` 协议（常规安装版 `WindowsVault` / 便携版显式明文 `PlaintextCredentialProvider` 读自 `private/OnlineTrader-defaults.json`） | 随交付与用户编辑持久保留 | 便携目录使用相对路径与显式明文凭证文件以支持目录拷贝迁移，更新时保留根目录既有配置；所有凭证后端脱敏 `__repr__`，严禁进入受管更新载荷（`ONLINE_TRADER_UPDATE_PAYLOAD/1`）、日志、IPC 或诊断报告 |
| **可选算法执行配置** | `<runtime-root>/algo-execution.json`（`ONLINE_TRADER_ALGO_EXECUTION/1`） | 本机随用户编辑持久保留 | 默认关闭；非法配置或包缺失时 fail-closed 退回原生执行；不包含于受管更新载荷中 |
| **可选双行情源配置与有界录制** | `<runtime-root>/market-data.json`（`ONLINE_TRADER_MARKET_DATA/1`）及配额受限的旁路录制文件 | 本机可选配置与有界非权威旁路数据 | 默认 `TQ_ONLY`；非法配置或缺少 `openctp-ctp` 时 fail-closed 退回仅天勤权威；录制受字节/文件配额限制，绝非交易或恢复权威 |
| **页面草稿与未决命令** | Workbench 进程内存（`CommandBus`） | 仅当前 UI 进程存活 | 不落盘 `QSettings`/注册表，重启后丢弃 |

---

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
