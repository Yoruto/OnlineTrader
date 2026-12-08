# 交易运行时与执行合同

本文定义唯一生产路径 **Standalone Trading Runtime** 如何将策略目标与用户指令转化为持续可用且安全的柜台委托执行。

---

## 核心交易原则（最高设计准则）

1. **交易持续可用原则（非阻塞交易）**：只要**账号数据正常、行情正常、策略正常**，系统就必须保持能够进行交易。无论出现什么核对或判断类问题（如无法核对持仓、无法判断委托等），都不能阻塞交易进行。
2. **委托/订单/持仓二元归属原则**：所有委托、订单与持仓**只分为两类**——**本机记录的人工操作**与**非人工操作（无论是否由本机策略进行）**。在进行持仓收敛、撤单、平仓、预算核算与保护等处理时，只按照这两类进行区分与处理，不再额外拆分多套归属态。人工与策略视为两条独立路径，各自运行互不牵连；**无法区分的一律按策略（非人工）处理**，且归属一切以当前运行的本机记录为准。归属判定、份额记账、重启跨日处理与"目标"术语的唯一定义见 [ownership.md](ownership.md)。
3. **`NOT_STARTED` 零自动交易铁律**：只要用户没有启动策略（冷启动或跨交易日换日后处于 `NOT_STARTED`），Runtime 只同步柜台事实、推算目标并预览，**严禁执行任何自动开仓、自动平仓或自动撤单**。用户显式发起的人工操作（如人工减仓、撤单）不属于自动交易，必须照常放行，不得被该铁律拦截。
4. **策略职责与目标持仓语义**：策略只负责判断「在合适的点位买卖」以及「买多少」。目标持仓是执行意图而非必须 100% 达成的硬约束——期货市场不保证一定能成交，未成交或部分成交属于正常结果，不得因目标未满足而阻塞、重试风暴或强追。
5. **开仓宽松、平仓严格（非对称执行）**：
   - **开仓宽松**：能成交多少算多少，买不到就算了；不在有效开仓点位时不强追补仓，剩余未成部分到期（撤单、点位失效或日内边界）直接放弃，不制造额外阻塞分支。
   - **平仓严格**：止损、止盈、保护、强平与收敛平仓一旦到达目标点位，必须及时、持续执行直至目标完成（遵循共享退出预算、撤单恢复探测与 8 秒防重规则），不得因开仓侧的宽松语义而放松。

Standalone 保留的**极简物理防线**包括：`NOT_STARTED` 零自动交易、连接/重连实时柜台快照等待、交易所交易时段与新开仓 `QUOTE_AGE` 门禁、未确认子单 8 秒短时防重（含 60 秒开仓冷却与 8 秒人工仓保护等待）、SHFE/INE 分桶不一致保护、交易所拒单退避，以及 `E_STORAGE` 存储损坏停机（旁路 `ManualOrderOrigins` 单日单次加载与尽力写入异常不触发停机）。

---

## 1. Standalone 核心执行不变量

1. **单 Owner / 单 Sender / 单写者**：整个 Runtime 生命周期内只有一个 `StandaloneDsvOwner` 持有 `DsvSdkAdapter` 发送权，并由单一线程写入当前 boot 的临时 `Journal`（退出即删除，绝不跨 boot 交接）。
2. **`commit-before-send`**：任何开仓、平仓或撤单在调用 SDK 发送前，必须先在临时 `Journal` 完成落盘提交。
3. **未确认子单的 8 秒短超时防重与迟到重绑（`sdk_reconciliation.py` / `controller_reconciliation.py`）**：
   - 若 SDK 调用结果未知（`SEND_POSSIBLE` / `UNKNOWN`）或停留在 `CALL_RETURNED`，保留最大可能剩余占量防止短时间重复报单；
   - 使用单一 `_unconfirmed_first_seen` 缓存与 `_reconcile_unconfirmed_orders()`（无独立后台 Probe 状态机或第二套只读 SDK 连接）：当重连新快照或单调计时超过 `_STANDALONE_UNCONFIRMED_TTL_SECONDS = 8.0` 且当前实时柜台快照确认不存在该活动委托或对应成交时，经 `local_ttl_expiry` 释放本地占量（保留原始 `send_state`、绝不伪造 `DEFINITELY_NOT_SENT`）；OPEN 释放后启用 60 秒防重冷却，REDUCE 释放后若同向存在人工仓则启用 8 秒保护等待；
   - 若已释放子单后续收到迟到原生 `ORDER`/`TRADE` 回报（含 `settle()` 之后），自动撤销 `local_ttl_expiry` 并重新绑定归属继续管理，不抛 `E_DSV_NATIVE_FACT` 锁死合约。
4. **撤单保留预占与周期恢复**：撤单请求、超时与重试期间保留原预占。停滞撤单按 5 秒间隔重试至 4 次（记录 `ORDER_CANCEL_TIMEOUT_EXHAUSTED`），之后每 120 秒持续执行恢复探测（无累计 12 次永久停撤上限）；遇 `E_DSV_MARKET_PHASE` 本地拒撤时回滚本次计数且不触发冷却。
5. **共享退出预算与实时分桶路由（`order_risk.py` / `target_execution.py` / `controller.py`）**：
   - 半仓止盈、固定止盈止损、移动止盈、收盘强平、手动平仓与收敛平仓共享账户、合约、方向和可平桶预算；
   - Standalone 平仓路由直接以柜台实时持仓与今昨仓为准（`standalone_external_model=True`）；`SHFE`/`INE` 按今昨分桶路由（当日策略持仓优先 `CLOSETODAY`，当 `position_buckets_inconsistent=True` 时保守延后 `MISSING_TODAY_HIS_BUCKETS` 避免误发平今/平昨），`DCE`/`CZCE`/`CFFEX`/`GFEX` 显式启用 `historical_first_on_combined=True`；
   - 保护平仓与分离减仓**不再**因 `EXTERNAL_ORDER_PRICE_CONFLICT` 永久阻断；仅当本轮主动对交叉非人工挂单发起撤单时保留 1 轮 `CANCELLING_NON_STRATEGY_ORDERS` 等待，避免同轮触发交易所自成交拒单。
   - 新准备子单立即占用本轮额度，可独立证明的剩余额度按：**撤单 → 强平与止损 → 其他保护与人工平仓 → 账户收敛 → 普通开仓** 优先级分配。

---

## 2. 全账户目标持仓收敛与二元归属模型

Standalone 通过 `manual_inventory.py` 与 `dsv_storage/manual_origins.py` 将所有持仓与挂单严格划分为**本机记录的人工操作**与**非人工操作**两类，按合约和方向合并策略目标与本机当日人工剩余仓，对超出合并目标的实际持仓执行收敛：

| 场景 | Standalone 现行合同 |
| --- | --- |
| **尚未启动策略（`NOT_STARTED` / `DISARMED`）** | 同步柜台事实、对配置合约执行 Plan B 推算目标、为有仓非配置合约设定目标 `0` 并在 Workbench 预览差异；**严禁任何自动开仓、自动平仓或自动撤单**（仅响应用户显式发起的人工操作）。 |
| **用户停止策略后（`USER_STOPPED` / `DISARMED`）** | 停止新开仓与自动账户收敛（撤销残留自动收敛单），保留既有在手策略持仓的止损/止盈/强平保护退出。 |
| **启动策略后（`TRADING` / `ARMED`）** | 开仓侧宽松（能买到就买，买不到作罢）、平仓侧严格（到点位及时平）；买卖点优先于目标持仓：若合约已有同向非人工持仓（含启动前人工减仓后剩余仓或未识别同向仓）且当前恰好满足有效开仓点位，直接按策略手数补买差额（如 2→5 买 3 手），不在开仓点位时绝不强追补仓；非开仓点位的未识别/隔夜/超额非人工仓及非配置合约仍由单一 `_plan_side_close()` 统一执行 Actual → Target 收敛；优先撤销交叉非人工挂单；按优先级分配退出与开仓额度。 |
| **非配置合约存在持仓** | `DsvSdkAdapter._capture_account_positions()` 统一抓取全账户持仓快照并复用于非配置合约订阅与收敛，策略目标为 `0`（保留本机当日人工仓），`ARMED` 后以激进限价平掉超额仓位。 |
| **实际持仓与目标方向相反 / 同向多余** | 先撤销交叉非人工挂单并激进限价平清反向/多余持仓，再按策略规则维护目标方向。 |
| **存在活动挂单与在途占量** | `target_execution.py` 统一核算 `Actual / Desired / Pending`；当某侧收敛差额归零但仍有在途收敛平仓单时立即提交撤单（`CANCELLING_EXCESS_CLOSE`）。 |
| **单合约异常或不可交易** | 某合约处于休市、集合竞价、停牌、涨跌停封板、过期或事实缺失时，仅单合约隔离等待，**绝不连坐或阻塞其他合约开平仓**（`sdk_adapter.py:opening_limit()` 不再因全账户某未配置合约缺字段而阻断其他合约开仓）。 |

---

## 3. 日内交易边界、Plan B 启动推算与跨交易日处理

1. **日内定位与权威交易日**：现阶段仅支持日内交易，不延续上一交易日策略持仓与旧报单意图。交易日由权威交易日历与柜台事实确定，不以自然日 00:00 切分；同交易日凌晨重启不执行跨日清仓，当日成交次数与止损统计在连接账号后通过柜台数据查询重建（见 [ownership.md](ownership.md) 第 4 节）。
2. **跨交易日换日与零自动操作原则（`runner_protection.py` / `controller_reconciliation.py`，完整规范见 [day-rollover.md](day-rollover.md)）**：
   - 连续运行进入新交易日时，仅在 `synchronized=True` 且 `broker_order_snapshot_complete=True` 后，`_expire_prior_day_local_orders()` 对柜台快照中已不存在的上一交易日未决本机子单记录显式本地交易日过期事实（`cross_day_local_expiry`，记录 `CROSS_DAY_ORDER_AUTO_EXPIRED`），保留原始 `send_state`/`broker_state`/`native_id`/`filled_qty` 绝不伪造 `DEFINITELY_NOT_SENT`；若柜台仍返回 `ALIVE` 则继续保留占量，遇到 `day < old_day` 倒退则忽略并记录 `TRADING_DAY_REGRESSION_IGNORED`；
   - 重置上一交易日策略持仓记录、到期天数缓存与日内冷却计时器，并将 `auth_mode` 重置为 `NOT_STARTED`（`running=False`）；历史交易日迟到成交仅记账（`PRIOR_DAY_LATE_TRADE_RECORDED`）绝不恢复旧策略周期；在用户显式点击启动策略前**不执行任何自动平仓或自动撤单**；用户点击启动后由统一收敛（`plan_convergence`）一并清理隔夜昨仓与非策略挂单。
   - 已移除独立 `cross_day_cleanup` 自动平仓状态机、跨日人工处置按钮、确认弹窗与 `RESOLVE_CROSS_DAY_ORDERS` 命令入口。
3. **Plan B 启动推算（`startup_inference.py` / `runner_preview.py`）**：
   - 通过唯一权威交易日历（`gateway/native_days.py`）与日历驱动覆盖的分钟 K 线（`sdk_adapter.py` 动态订阅当日完整跨度，移除 400 根截断）对配置合约做启动推算：
     - **`PROVED`**：完整证据下当日成交与 K 线信号匹配策略规则且未触发止损/全平/强平（或空仓基线），保留策略目标并建立均价/`peak`/`half_stage` 基线；进入本 boot 正常执行（`ACTIVE_IN_BOOT`）后不再被 Plan B 覆盖。
     - **`UNPROVED`**：非信号点位、昨仓（`UNPROVED_OVERNIGHT_POSITION`）、已触日停/止损残仓，或 Standalone 证据不完整但持有非人工实仓时的立即降级结论，目标设为 `0`（`ARMED` 后清仓）。
   - **取消 `STARTUP_EVIDENCE_PENDING` 阻塞**：Standalone 下 `runner_preview.py` 永不置 `trade_statistics_pending=True`，不再设置 30 秒行情等待孤立期；遇到证据不全时立即按当前实仓降级为 `PROVED`（空仓）或 `UNPROVED`（有非人工持仓），确保不阻塞正常交易。
4. **日内目标归并与热新增**：同一开仓目标的多次撤改子单归并为 1 次策略目标；区分 `DAILY_TARGET_LIMIT` / `NET_LOSS_STOP`（禁开新仓，不强平合法在手仓）与已实现止盈日停。运行中 `SAVE_DSV_PARAMETERS` 通过异步非阻塞探测（`probe_added_contract_quotes` / `advance_pending_control_tasks`）热增合约，不阻塞风控主循环。

---

## 4. 统一市场交易权限与集合竞价门禁

Runtime 按合约独立计算市场阶段与权限（`market_phase`、`can_open`、`can_close`、`can_cancel`、`continuous_matching`、`status_source`）：
- **权限来源**：优先使用可选实时交易状态（`TqApi.get_trading_status`，无商业权限或超时自动无错降级）；否则通过 `TradingCalendar.session_phase_query()` 基于权威交易日历或合约 `quote.trading_time` 推断当日盘段（`schedule_source='INFERRED'`，`status_source='QUOTE_TRADING_TIME_INFERRED'`）裁决当下权限（实时开平仓不以历史多日日历完整为前提），并结合柜台拒单回报修正。非配置合约无 TQ 交易日历时仅构建 `complete=False` 推断时段，严禁伪造 `complete=True` 或用于历史 `native_day()` 归属证明。
- **时钟异常不覆写有效盘段**：在 Standalone 下，`clock_unverified` 仅记录遥测告警，不再覆写有效的 `TQ_TRADING_STATUS` 或合法日历盘段，亦不阻塞收盘强平（`_timed_close`）。
- **策略限制与减仓分离**：`participate_auction=False` 与 `no_open_after_open` 仅约束普通策略开仓；进入连续交易后（含开盘首分钟）立即允许收敛平仓、保护平仓与手动平仓。
- **集合竞价与非连续阶段**：开盘前、撮合期（开盘前最后 1 分钟）、盘中休市、停牌及收盘后禁止主动开/平仓（撮合期禁止撤单）；集合竞价申报期仅在允许时撤销多余开仓单。
- **拒单与退避**：
  - `OPEN` 阶段性柜台拒单标记 `open_only=True`，仅约束 `can_open` 而**绝不关闭** `can_close` 或 `can_cancel`；`E_DSV_MARKET_PHASE` / `BROKER_MARKET_PHASE` 不计入收敛失败次数，采用 `(5, 15, 30, 60)` 秒退避并支持 `awaiting_status_transition`；
  - `TRANSIENT` 拒单按指数退避重试；保护退出与收敛平仓遇结构性拒单采用有界退避重试（分桶变化立即解锁），不永久锁死为 `EXIT_MANUAL_TAKEOVER_REQUIRED`。

---

## 5. 行情健康、新鲜度门禁、无效合约与双行情源

- **行情健康状态机（`market_health.py`）**：
  - Feed 级状态分为 `HEALTHY`、`DEGRADED`、`FEED_SUSPECTED_STALLED`、`RECONNECTING`、`RESYNCHRONIZING`、`CLOCK_UNCERTAIN`、`OWNER_STALLED`；其中 `FEED_ENTRY_BLOCKED_STATES` 仅包含 **`RECONNECTING`、`RESYNCHRONIZING`**（`FEED_SUSPECTED_STALLED`、`OWNER_STALLED`、`CLOCK_UNCERTAIN` 降级为监控告警不阻断交易），投影同步发布 `MARKET_FEED_<status>`；
  - 单合约状态分为 `FRESH`、`STALE`、`QUIET`、`MARKET_CLOSED`、`WAITING_FIRST_QUOTE`、`INVALID_QUOTE`、`SESSION_MISMATCH`；无 NTP（`CLOCK_UNVERIFIED`）场景下 `QUOTE_LEADS_LOCAL_UTC` 视为可用（`FRESH`），不锁平仓或开仓。
- **开仓新鲜度与 `QUOTE_AGE` 恢复**：
  - `DsvSession._quote_fresh_for_open()` 将时间戳完整性与 `max_quote_age_seconds` 解耦校验，**仅门禁新开仓**（返回 `QUOTE_AGE` / `FEED_HEALTH_BLOCK`），绝不阻断保护平仓或撤单；
  - 因 `QUOTE_REVISION_CHANGED`、`NATIVE_QUOTE_NOT_CURRENT` 或 `QUOTE_AGE` 暂缓的未发送开仓单不计入失败，保持 `AWAITING_FRESH_QUOTE` 并在收到更新鲜报价后自动重试。
- **无效/过期合约校验**：`configuration/rollover.py` 过滤过期/非法合约；`runtime/startup_metadata.py` 启动时聚合全部无效合约并在单次 `E_STARTUP_METADATA` 中完整列出；日历续展（`sdk_calendar_refresh.py`）在 Standalone 下仅跳过单个过期合约，不因单合约过期或节假日缺口中断全部合约续展。
- **可选只读辅源行情（CTP `MdApi` 旁路对照，P0–P2 已落地）**：
  - 配置文件 `<runtime-root>/market-data.json`（`ONLINE_TRADER_MARKET_DATA/1`，默认 `mode='TQ_ONLY'`，当前有效模式收敛为 `TQ_ONLY` / `DUAL_OBSERVE`；`DUAL_SELECTED` 与 `auto_failover_enabled` 预留未开放），关键字段含 `compare_tolerance_ms`（默认 `500`）、`summary_interval_seconds`（默认 `10`）、`ctp`（`enabled`、`front_profile_id`、`front_url`、`broker_id`、`credential_reference`、`isolation_mode`、`reconnect_backoff_seconds=(1,2,5,10,30)`、`max_queue_size=512`）及 `recording`（默认 `enabled=False`，配额 `8 MiB/文件`、`64 MiB/总计`、`8 文件`、`14400 秒`、`2048 缓冲`）；
  - 独立只读子进程 `gateway/ctp_worker.py`（`--ctp-md-worker`，stdin/stdout JSON-lines IPC、0.4s 退出看门狗、`>= 1e100` `DBL_MAX` 哨兵过滤）仅接收行情；Owner 侧 `dsv_runtime/market_feed.py` 按条数与时间预算非阻塞排空并做对称窗口匹配、P50/P95/P99 延迟/价差统计与有界录制；CTP 任何异常绝不影响主行情与交易链。

---

## 6. 运行模式、维护停机与账户冷切换

- **单一衍生模式（`runtime/maintenance_policy.py`）**：基于 Owner 单线程采集的只读 `ResponsibilitySummary`（`NONE` / `ACTIVE` / `DRAINING` / `UNKNOWN`）派生 `MONITORING` / `TRADING` / `DRAINING`，非存储类核对告警或 `clock_fault` 不再阻塞维护停机。
- **无平仓维护停机（`SAFE_STOP_FOR_MAINTENANCE`）**：在 `MONITORING` 下允许因 `SWITCH_ACCOUNT`、`UPDATE`、`RESTART_CONFIG` 触发无平仓安全停机并产出 `DSV_MAINTENANCE_COMPLETION/1` 回执，`shutdown.py` 绝不触发 `FLATTEN_THEN_STOP`。
- **账户冷切换**：保持 Workbench 打开，后台安全退出旧账户 Runtime 后再拉起新账户 Runtime，不做同进程 SDK 热切换。

---

## 7. 可选算法执行（Adaptive + TWAP）运行时合同

- **零静态依赖与默认关闭**：核心代码不静态导入 `optional/algo_execution/`；配置 `<runtime-root>/algo-execution.json`（`ONLINE_TRADER_ALGO_EXECUTION/1`，优先级 `EMBEDDED > STANDALONE_FILE > DEFAULT`）默认 `enabled=False`，支持环境变量 `ONLINE_TRADER_DISABLE_DEV_ALGO_DISCOVERY=1` 禁用开发态发现；状态集合为 `DISABLED` / `READY` / `MISSING` / `INCOMPATIBLE` / `LOAD_ERROR`，任何配置非法、包缺失或 `API_VERSION != 1` 均 fail-closed 退回原生执行。
- **严格作用域与核心终审门禁（`algorithm_port.py` / `controller_algo.py`）**：
  - 仅作用于普通开仓（`ALLOWED_ALGO_CATEGORIES = {'ORDINARY_OPEN'}` 且 `entry_kind == 'NORMAL_ENTRY'`），严禁介入平仓、止损、保护、收盘强平、人工平仓、收敛或延续开仓；
  - `validate_execution_proposal()` 强制核验 `plan_revision == target_revision`、`uncertain_qty == 0`、无撤单在途、连续交易且报价新鲜、涨跌停边界、真实 Decimal `tick_size` 对齐、`strategy_price_cap` 及 `max_child_qty >= min_order_qty` 与可执行尾单约束；
  - 核心默认参数：`aggressive_offset_ticks=3`（上限 `50`）、`min_reprice_interval_ms=1000`、`price_velocity_window_ms=3000`、`velocity_aggressive_ticks=2`、`patience_timeout_ms=3000`、`twap_duration_seconds=120`、`twap_slices=4`、`twap_min_slice_qty=1`（支持 `AlgorithmContractOverride` 单合约覆盖）。
- **结果分流与故障隔离（`controller_algo.py`）**：明确区分 `NATIVE`、`PROPOSAL`、`WAIT`（保持 `ALGO_MARKET_WAIT` 不回退原生）与 `STOP_REMAINING`（`entry_stopped=True` 并撤剩余在途开仓单，完整保留已成交持仓与保护平仓）；支持 `DIRECT`/`TWAP`（`VWAP`/`POV` 预留拒绝）与 `PATIENT`/`NORMAL`/`AGGRESSIVE` 定价；`AlgorithmExecutionSupervisor` 实施单计划故障隔离（`faulted_plans`）与 20 ms 耗时告警，`AlgorithmExecutionMetricsTracker` 统计定向滑点与成交率。

---

### 算法时钟、行情采样与成交指标

TWAP 以 Runtime 注入的 `active_elapsed_ms` 推进。只有连续交易、行情新鲜且允许开仓的时间计入计划，暂停期间调用 `pause_plan_clock()`，恢复后继续累计。价格速度仅在 `quote_version` 更新时采样，按 `price_velocity_window_ms` 取窗；缓冲溢出标记 `velocity_data_incomplete`，行情过期、离开连续交易、断线、换日或会话代际变化时重置采样。

计划创建时固定理论参考价和初始对手价。成交指标扣除计划开始或恢复时的 `baseline_filled_qty` 与 `baseline_entry_notional`，参考价或最小变动价位缺失时，相应指标返回 `None`。

## 8. 异常分级、有界调度、进程身份与时钟

- **Owner 异常分级（`runtime/owner_tick.py`）**：
  - `TRANSIENT_DISCONNECT` / `_TRANSIENT_TICK_CODES`：网络断连及所有非存储类事实/归属/作用域异常均按瞬时重试处理，保留授权代际不全局撤防（`_PERSISTENT_DISARM_CODES` 当前为空集）；
  - `FAIL_STOP`：仅限 `E_DSV_STORE`、`E_DSV_OWNER`、`E_DSV_SDK_OWNER`、`E_STORAGE` 等存储或核心所有权损坏，立即安全停机。
- **授权代际（`authority_generation`）**：自动 `arm=True` 绑定当前代际；人工 `STOP`/`PAUSE` 立即作废代际防复活，瞬时断线重连保留代际。
- **时钟与跨日续展**：执行器使用应用内 NTP 校准的 UTC（单调时钟推进）；Standalone 下时钟未就绪仅记遥测告警，不设 `clock_recovery_required` 锁交易，亦不阻断 `ARM_ENTRIES`/`SAVE_DSV_PARAMETERS`/`MANUAL_OPEN` 或维护停机。跨日运行超出原日历覆盖时自动续展下一交易日并保持换日后 `DISARMED`。
- **单轮有界调度、单一权威与进程生命周期**：
  - `ControlServer.serve()` 按 `P0/P1/P2`（事实与时钟、风险保护、账户收敛与开仓）优先，随后有界入站命令受理（`25 ms` 预算）与 `P3` 低优控制面异步任务（`15 ms` 预算，如热新增合约元数据探测 `probe_added_contract_quotes` / `advance_pending_control_tasks`）；
  - `config_revision` 由 `DsvSession._state['config_revision']` 作为唯一领域权威；当前 boot 命令回执统一落盘临时 `Journal`，供当前 boot 按原命令查询。下一 boot 从柜台重新同步事实；
  - `RuntimeLock` 仅负责 Owner 防双开，存活探测与防 PID 复用退出等待收敛至 `runtime-instance.json`（`runtime/instance_registry.py`，记录 `process_started_ns`/`boot_id`/`startup_phase`）+ `runtime/process_identity.py`（Win32 `GetProcessTimes` + `WaitForSingleObject`）；`ClockActivity` ACL 收紧为 `OW+BA+SY`（剔除 `AU`）；Named Pipe 由单一 `_PipeHandleOwner` 状态机与引用计数管理关闭。
