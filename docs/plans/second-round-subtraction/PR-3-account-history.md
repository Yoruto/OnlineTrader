# PR-3：历史账单结构瘦身

## 1. 目标

将当前混装在 account-history.db 中的盘中实时观察快照与官方历史结算数据分开。

目标模型：

- 当日账户事实：直接来自实时柜台，只在 Owner 内存态和只读实时发布中存在。
- 历史交易日事实：只缓存官方结算单，按账户和交易日保存。
- 查询层：不再把盘中观察快照和官方结算单拼接成同一份“历史事实”。

本 PR 排在 ViewProcess 合并之前。这样 PR-4 迁移到 Workbench 的就是干净的历史查询接口，不必先迁移旧快照读取、随后再重写。

## 2. 当前复杂度与问题

当前 runtime/account_cache.py 同时维护：

- broker_snapshots：盘中实时账户快照。
- observed_orders：从实时快照观察到的委托变化。
- history_coverage：实时快照覆盖信息。
- historical_trades、historical_positions、historical_funds：官方历史结算数据。
- history_sync_status：历史同步状态。

BrokerHistoryWriter 同时承担实时快照异步写入和官方历史批次写入，并维护快照优先级队列、快照序号、业务哈希、观察委托哈希、同步 Token 和多类合并逻辑。

盘中快照不是官方历史结算数据。两者混用使资金覆盖、成交去重、历史覆盖和报表拼接变得复杂。

## 3. 目标数据模型

### 3.1 当日数据

当日资金、持仓、委托和成交：

- 从 Owner 的实时柜台快照/实时投影读取。
- 不写入 account-history.db。
- 不用盘中快照覆盖历史结算资金。
- 断线时显示实时数据不可用或过期，不把最后一次盘中值伪装成官方结算结果。
- 当日订单只作为实时账户事实展示，不进入本轮历史委托同步。

### 3.2 历史数据

仅缓存已结束交易日（T-1 及以前）的官方结算数据。

建议新表结构：

historical_trades：
- trading_day TEXT NOT NULL
- contract_id TEXT NOT NULL
- direction TEXT NOT NULL
- offset TEXT NOT NULL
- trade_id TEXT NOT NULL
- source_name TEXT NOT NULL
- payload_json TEXT NOT NULL
- observed_at_utc TEXT NOT NULL
- PRIMARY KEY (trading_day, contract_id, direction, offset, trade_id)

historical_positions：
- trading_day TEXT NOT NULL
- contract_id TEXT NOT NULL
- source_name TEXT NOT NULL
- payload_json TEXT NOT NULL
- observed_at_utc TEXT NOT NULL
- PRIMARY KEY (trading_day, contract_id)

historical_funds：
- trading_day TEXT PRIMARY KEY
- source_name TEXT NOT NULL
- payload_json TEXT NOT NULL
- observed_at_utc TEXT NOT NULL

history_sync_status：
- trading_day TEXT NOT NULL
- category TEXT NOT NULL
- status TEXT NOT NULL
- source_name TEXT
- record_count INTEGER NOT NULL DEFAULT 0
- reason TEXT
- updated_at_utc TEXT NOT NULL
- PRIMARY KEY (trading_day, category)

数据库由 broker_history_scope 绑定单一账户与 Provider，因此上述主键不重复加入 account_key。若未来改成多账户共用一个 DB，必须将 account_key 加入所有唯一键。

source_name 作为来源元数据保留，但不参与业务唯一键：本方案每个账户/交易日只接受一个权威官方结算来源，不能把来源不同的同一笔交易重复保留成两笔。

### 3.3 成交唯一键为什么必须包含合约、方向和开平

禁止使用 (trading_day, trade_id)。

国内期货各交易所独立编排成交编号，跨交易所可能出现相同编号；同日同合约的不同方向或开平记录也不能只凭编号合并。

使用 (trading_day, contract_id, direction, offset, trade_id)。

要求：

- contract_id 是完整规范合约 ID，必须包含交易所前缀，例如 SHFE.rb2701。
- direction 与 offset 必须是规范枚举值。
- 例如同一交易日 SHFE.rb2701 与 DCE.m2701 都出现 trade_id=100，必须保留为两条；同一合约同一编号的 BUY/OPEN 与 SELL/CLOSE 也必须分别保留。
- trade_id 使用结算单原始成交序号；结算单缺失编号时，保留解析器当前确定性回退规则，并保证重复拉取幂等。
- 同一业务键再次拉取时更新原记录，不增加重复行。
- 新键不同的跨交易所、方向或开平记录必须共存。

## 4. 同步状态

同步状态按 (trading_day, category) 记录，而不是只按 category 记录整段区间。

每个交易日、每个类别保留：

- RUNNING
- COMPLETE
- COMPLETE_EMPTY
- FAILED
- UNAVAILABLE

区间级的 PARTIAL 是查询结果的聚合状态，不要求额外保存一张复杂的区间状态表：

- 区间内所有日期都 COMPLETE/COMPLETE_EMPTY：区间完整。
- 部分日期成功、部分失败：显示 PARTIAL，并指出失败日期。
- 全部不可用：显示 UNAVAILABLE。
- COMPLETE_EMPTY 必须与 FAILED 区分，不能把“没有成交”当作查询失败。

历史资金只有成功取得官方结算数据后才能写入。失败、未查询、柜台不支持和成功空结果不能互相覆盖。

## 5. 交易日边界与数据源

1. 只请求 T-1 及以前的已结束交易日。
2. T-1 由权威交易日历计算，不是自然日减一天。
3. compute_recent_trading_days() 等最近 N 日计算不得包含当前交易日。
4. 手动选择区间时，只查询权威交易日历覆盖的已结束交易日。
5. 没有完整权威交易日历时，不以周一至周五推算；返回明确不可用状态。
6. 当前交易日由实时柜台数据提供，不向 CTP 历史结算查询请求当前未终盘交易日。
7. TQKQ 不支持官方结算单时，诚实返回 UNAVAILABLE，不拿实时快照冒充历史。

### CTP 查询限流

- 复用现有 SimNowCtpHistorySource 和 --ctp-settlement-worker。
- 同一个交易日的结算单只查询/解析一次，再将同一份官方结果分发到 TRADES、POSITIONS、FUNDS。
- 不为三个类别分别发起三次相同结算单查询。
- CTP 查询按柜台限制串行执行，遵守 1 req/s，不并发轰炸。
- 一个查询批次结束后释放批次缓存；下一次显式同步必须重新验证数据，不使用无限期内存缓存。
- 结算查询进程只允许认证、登录和结算单查询，不得获得下单/撤单能力。

## 6. Worker 与职责迁移

### 从 Owner 移除

文件：runtime/owner_tick.py

- 删除每 10 秒的实时账户快照历史采集。
- 删除用于快照 Writer 的 regular/priority 队列调用。
- 删除将 15:00、02:30 等调度时点转成盘中快照写入的路径。
- 不删除 Owner 本身的实时账户快照采集；它仍是策略、风控和 AccountPublication 的必要事实。

文件：runtime/target_owner_startup.py

- 不再创建实时快照型 BrokerHistoryWriter。
- 不再在 Owner 启动流程中创建 AccountHistorySyncWorker。
- 不再让历史缓存写入失败影响 Owner 的启动/运行诊断路径。
- 保留 Owner 对实时账户事实的同步、校验和发布。

### 移到 Workbench

文件：desktop/workbench_ui/account_history.py、desktop/runtime_client/ 及必要的后台 Worker：

- 历史同步由 Workbench 发起和管理。
- CTP 结算查询在 Workbench 后台 Worker/只读子进程中运行。
- UI 线程只提交任务、接收结果和刷新表格。
- 历史 DB 写入不得发生在 UI 线程。
- 历史 DB 读取也使用只读连接。
- Workbench 关闭时取消/等待后台任务；不能遗留无主同步线程。
- Owner 完全不等待历史同步。

## 7. 修复界面同步闭环

当前 AccountHistoryPanel.sync_account_trades_now() 实际执行 _reconcile() 并延迟刷新历史页面，没有调用 AccountHistorySyncWorker.request_range_sync() 或 request_full_sync()。

PR-3 必须把按钮真正接到历史同步 Worker：

- 按钮名称应表达真实行为，例如“同步历史结算单”。
- 启动同步后显示所选日期范围和类别状态。
- 重复点击同一范围时合并/拒绝重复任务，不重复触发 CTP 请求。
- 支持最近 5 个已结束交易日自动回溯。
- 超出最近 5 日的数据由用户显式选择区间或全量同步。
- 全量同步按权威交易日历分批，遵守 CTP 限流。
- 当前交易日不进入历史同步；若用户选区间包含当前日，当前日仍由实时视图展示，不生成历史结算记录。
- 同步失败保留上次成功缓存，并显示失败日期和原因。

原来的“立即同步当日成交”如果只是触发 Owner reconcile，应改为独立的实时核对动作，不能冒充历史同步。若该按钮没有独立必要性，则删除，避免两个不同业务共用一个按钮。

## 8. 迁移策略

现有 account-history.db 中可能已经有用户积累的官方历史结算数据。迁移不能简单删除整个数据库。

建议：

1. 引入新 Schema 版本。
2. 在同一账户 Scope 下创建新结构。
3. 将旧 historical_trades 映射到新成交唯一键；positions/funds 映射到新键。
4. 对迁移时发生的新键冲突比较完整 payload：
   - 完全相同：幂等去重。
   - 内容不同：不静默覆盖，标记对应交易日/类别需要重新拉取官方结算单。
5. 成功迁移后才移除 broker_snapshots、observed_orders、history_coverage。
6. 保留迁移前 DB 备份，直到新 Schema 的读写和报表验收通过。
7. 迁移过程必须事务化、可重入；失败时保留旧 DB 可读。
8. 旧 history_sync_status 只有类别级区间状态，不能直接证明每个交易日都已成功。只有能由原始同步结果证明完整的日期才迁移为 COMPLETE；无法证明的日期标记为待重新核验，并在后续同步中重新获取官方结算单。

注意：旧主键若已经把跨交易所同号成交覆盖，旧库中不存在的记录无法靠本地迁移恢复。只能重新从官方结算单拉取。

## 9. 不在本 PR 修改

- Owner 实时账户快照的采集、完整性校验和交易用途。
- AccountPublication 的实时账户展示能力。
- Journal、ManualOrderOrigins 和 ViewProcess。
- 历史结算单解析的权威字段含义。
- DSV 策略与订单执行逻辑。

## 10. 验收

详细测试见 test-matrix.md。本 PR 至少必须证明：

- 实时当日数据不再写入历史 DB。
- 历史 DB 中没有 broker_snapshots、observed_orders、history_coverage。
- 三类官方历史数据可正确查询和导出。
- 成交唯一键可容纳跨交易所同号、同合约不同方向/开平记录。
- 完全重复同步幂等。
- 当前交易日不被错误当成官方历史日。
- 无权威交易日历时不猜交易日。
- CTP 请求限流和单次结算单多类别复用正常。
- 历史同步与数据库 IO 不影响 Owner tick、报单和风控。
- UI 按钮真正启动同步，而不只是 reconcile 后刷新。
