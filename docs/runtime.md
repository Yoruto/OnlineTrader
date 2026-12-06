# 交易运行时与执行合同

本文定义 Standalone Trading Runtime 如何将策略目标与用户指令转化为安全的柜台委托执行。

---

## 核心交易原则（最高设计准则）

1. **交易持续可用原则（非阻塞交易）**：只要**账号数据正常、行情正常、策略正常**，系统就必须保持能够进行交易。无论出现什么核对或判断类问题（如无法核对持仓、无法判断委托等），都不能阻塞交易进行。
2. **委托/订单/持仓二元归属原则**：所有委托、订单与持仓**只分为两类**——**本机记录的人工操作**与**非人工操作（无论是否由本机策略进行）**。在进行持仓收敛、撤单、平仓、预算核算与保护等处理时，只按照这两类进行区分与处理，不再额外拆分多套归属态。

> [!NOTE]
> **Standalone 实现落地说明**：Standalone Trading Runtime 已按上述两条原则完成 P0–P3 简化落地：非存储类异常不再触发 `PERSISTENT_DISARM` 全局停机；跨交易日自动清理旧未结子单；NTP/时钟异常仅记录告警不阻断开平仓与收盘强平；单合约异常不连坐全账号；取消 `STARTUP_EVIDENCE_PENDING` 阻塞与 `trade_statistics_pending` 阻断；`UNKNOWN`/`CALL_RETURNED` 未确认子单改为 8 秒短超时防重并在柜台快照无该挂单时自动释放；平仓路由直接以柜台实时持仓与今昨仓为准（不再因内部批次重放或 `EXTERNAL_ORDER_PRICE_CONFLICT` 阻断保护平仓）；工作台与投影收口为「本机人工 / 非人工」二元分类。下文 §1–§3 保留的严格核对细则仅适用于 Replacement/Legacy 对照路径，Standalone 保留的极简物理防线为：`DISARMED` 零自动发单、实时连接快照等待、交易所时段与开仓 `QUOTE_AGE`、8 秒短时防重、拒单退避与 `E_STORAGE` 停机。

---

## 1. 核心执行不变量

1. **单 Owner / 单 Sender / 单写者**：整个 Runtime 生命周期内只有一个 `StandaloneDsvOwner` 持有 `DsvSdkAdapter` 发送权，并由单一线程写入当前 boot 的临时 `Journal`。
2. **`commit-before-send`**：任何开仓、平仓或撤单在调用 SDK 发送前，必须先在临时 `Journal` 完成落盘提交。
3. **`UNKNOWN` 保守占量与证据闭环**：若 SDK 调用抛出异常或结果未知（`SEND_POSSIBLE` / `UNKNOWN`），按最大可能剩余数量计入在途占量。在获得明确柜台回报或完整同日独立核对证据前不得重复使用该额度。开仓仍须通过订单同步与事实核对，保护性平仓按方向和可平桶独立裁决。完整持仓快照可用于预算，子单待核对时仍在工作台保持核对状态。
   - **非阻塞单活线程探测与代际提交校验**：自动诊断探测与人工 `RECONCILE` 共用严格单活线程后台探测状态机（`IDLE` / `RUNNING` / `TIMED_OUT` / `COMPLETED` / `CLOSED`，不阻塞交易主线程）；探测超时后立即递增代际并撤销结果使用权限，但**在旧探测线程实际退出前禁止发起新探测**（正常合约继续运行，异常合约保持隔离，并在投影与工作台提示 `RECONCILE_PROBE_TIMED_OUT_WAITING_EXIT`）；异步发起 `REQUEST_RECONCILIATION` 时返回 `COMMITTED` 而非 `SUCCEEDED`；负向核对证据携带完整代际并在 `commit` 时二次复核，期间断线/换代/换日/时钟不可信立即作废。
   - **正向存在性持久化**：一旦主连接或独立探测观测到某笔异常委托的柜台存在性，立即写入当前 boot 临时 `Journal`（`broker_presence_observed`），在同次 boot 与重放恢复中永久否决负向核对释放。
   - **跨交易日异常委托受限人工恢复**：严禁常规自动核对或普通 `RECONCILE` 释放上一交易日未结异常委托；系统显式标记 `CROSS_DAY_MANUAL_REVIEW_REQUIRED`，提交前强制复核时钟、快照完整性、活跃盘段交易日一致性及无在途/待消费后台探测；仅允许在**无任何正向柜台存在证据、无 `native_id`/成交/柜台活动委托、且策略持仓单满足柜台实际持仓与内部批次账本完全一致**（未归属持仓的收敛平仓单 `convergence_order=True` 无策略批次账本，仅校验 `position_known=True` 与无活动委托，结案后交由 `plan_convergence` 按实时柜台持仓重算差额）的前提下执行受限结案。严禁人工处置直接覆写派生持仓 `owned`；结案及结案失效均统一全局停开全部合约剩余开仓（保留已有持仓保护性平仓与风险收缩超额撤单）；脱离或先于 `ORDER` 到达的迟到 `TRADE` 同样直通原生事实核算，一旦推翻人工结案立即自动失效、恢复原撤单生命周期并交由原生事实与冲突隔离处理。
4. **撤单保留预占**：撤单请求、超时和重试耗尽均保留原预占。超额撤单优先使用可撤子单，仅 `ALIVE`、非 `sync_missing`、非 `SEND_POSSIBLE` 且非人工恢复旧撤单的有效在途撤单（`cancel_retry_eligible` / `cancel_coverage_qty`）或本轮成功准备的撤单请求计入已安排撤销数量。
5. **共享退出预算与外部反向挂单冲突**：半仓止盈、固定止盈止损、移动止盈、收盘强平、手动平仓与收敛平仓共享账户、合约、持仓方向和可平桶预算。账户额度合并策略、人工、收敛、外部订单和柜台冻结的证据，已确认重叠只扣一次。上期所、能源中心独立核算今昨仓；外部平今单须由原下单时间和交易日历证明归属，交易日不明时保守约束今昨两桶。若存在反向外部挂单可能与保护平仓或分离减仓价格对敲，阻断本次发单并标记 `EXTERNAL_ORDER_PRICE_CONFLICT` 引导人工撤单。新准备子单立即占用本轮额度。持仓归零后，仍须核对该批次的本地执行责任才可结算。已完整确认成交但缺 `ORDER` 终态时，剩余数量与执行责任分别判断。

---

## 2. 全账户目标持仓收敛模型

Standalone 按合约和持仓方向合并策略目标与可证的本机当日人工剩余仓。柜台实际仓超过合并目标时，在扣除未结占量和既有退出责任后收敛。

| 场景 | 当前合同要求 |
| --- | --- |
| **启动但未启动策略（`DISARMED`）** | 同步柜台事实、对配置合约执行 Plan B 推算目标、为有仓非配置合约设定目标 `0` 并在 Workbench 预览差异；**严禁自动发单或撤单**。 |
| **停开后仍有已授权责任** | 停止新开仓和主动账户收敛，继续处理既有保护目标和风险收缩撤单。冷启动的持仓预览等待用户重新授权。 |
| **启动策略后（`ARMED`）** | 逐合约按 Actual 与 Target 执行收敛。优先撤销不再需要的委托。外部委托保留预占，可能与新委托对敲时等待相应委托解除。可独立证明的剩余额度按强平与止损、其他保护与人工平仓、账户收敛、普通开仓的顺序分配。 |
| **非配置合约存在持仓** | 只要柜台返回存在持仓或活动挂单，按需动态订阅行情，策略目标为 `0`，保留可证的本机当日人工仓，`ARMED` 后以激进限价（保护限价/对手价滑点截断至涨跌停并对齐 `tick_size`）平掉超额仓位。 |
| **实际持仓与目标方向相反** | 先撤销冲突挂单并激进限价平清反向持仓，确认归零后再按策略规则开立目标方向。 |
| **同向多余持仓** | 激进限价平掉超出目标的多余手数。 |
| **存在活动挂单与在途占量** | `target_execution.py` 统一核算 `Actual / Desired / Pending`（含 `SEND_POSSIBLE` / `UNKNOWN` / `CancelPending`）。当某侧收敛差额已归零但仍有在途收敛平仓单时，立即提交撤单（`CANCELLING_EXCESS_CLOSE`）。 |
| **某一合约无法交易** | 若某合约处于休市、集合竞价、停牌或涨跌停封板，单合约隔离排队等待下一个可交易时段，**不阻塞其他合约**。 |
| **`position_known=False`** | 单合约隔离为 `DEFERRED_FACTS_INCOMPLETE`，严禁以默认 0 持仓执行收敛或开仓。 |

---

## 3. 日内交易边界、Plan B 启动推算与合约级恢复

OnlineTrader 现阶段坚持日内交易与简化跨日恢复合同：
1. **日内定位与跨交易日不延续**：现阶段仅支持日内交易，不支持跨交易日延续策略持仓及旧报单意图。
2. **权威交易日界定**：交易日由权威交易日历与柜台事实确定，不以自然日期（00:00）变化作为跨日依据；同交易日凌晨重启不执行跨日清仓，也不重置当日成交次数与止损统计。
3. **跨日残余持仓目标归零**：上一交易日残余持仓（昨仓）策略目标一律设为 `0`；在满足交易权限（`ARMED`）和柜台事实门禁（`position_known=True`、今昨分桶完整且无未结冲突）的首个可平仓时机，通过统一平仓收敛流程清仓。
4. **上日行情缺失不阻塞残余清仓**：上一交易日 K 线或历史成交缺失不影响残余持仓清仓，也不要求恢复上一交易日策略开仓信号、均价基线或旧保护状态；仅当合约存在当日今仓或未确认交易日归属成交时，才校验当日分钟 K 线完整性。
5. **Plan B 仅作用于当前交易日**：Plan B 仅负责当前交易日的策略状态推算；今昨混合持仓按柜台今昨仓事实分别处理（昨仓收敛至 `0`，今仓执行 Plan B 核对）。
6. **跨日未终结委托仅作事实核对**：跨交易日未终结 `UNKNOWN` 委托仅保留事实核对、防重复平仓和风险占量责任（`CROSS_DAY_MANUAL_REVIEW_REQUIRED`），不延续旧开仓或追单意图。
7. **统一执行安全机制**：所有平仓行为（保护平仓、收敛平仓、待核对人工平仓）共用现有 `Controller`、共享退出预算与拒单分类退避机制（`NO_TRADING_PERMISSION` / `TRANSIENT` 退避 / `STRUCTURAL` 条件指纹上限），不新增独立交易执行引擎。

由于每次 boot 使用全新的临时 `Journal`，启动时通过**唯一权威交易日历**（`gateway/native_days.py` `classify_trading_day_attribution`，在保留 `native_day()` 严格实盘事实验证合同的同时覆盖开盘前 300 秒集合竞价与精确收盘整点边界，不保留生产路径日期猜测）、**日历驱动覆盖的分钟 K 线与完整性采集**（`sdk_adapter.py` 按日历全天分钟跨度动态订阅并移除 400 根截断，独立校验序列就绪、缓冲区未截断与全内容指纹，并以事件变化触发 + 有界退避重采）以及纯确定性推算函数（`startup_inference.py`）按合约独立判定三态恢复结论（`startup_recovery`）：
- **可证持仓（`PROVED`）**：完整证据下，当日开仓成交时间、方向与当日 K 线信号匹配策略规则且开仓至今未触发止损/全平/强平（或空仓基线），则保留策略应持目标并建立均价、`peak` 与 `half_stage` 基线；同交易日内已进入本 boot 正常执行生命周期（`ACTIVE_IN_BOOT` / `locked_by_boot`）后不再被 Plan B 覆盖。
- **不可证持仓（`UNPROVED`）**：完整证据下仍无当日开仓成交、非信号点位、上一交易日残留昨仓（`UNPROVED_OVERNIGHT_POSITION`）、或已触发日停/止损的残余持仓，目标一律设为 `0`（`ARMED` 后自动清仓）。
- **证据待核对（`EVIDENCE_PENDING`）**：当 `position_known=False`、今昨仓分桶不一致（`POSITION_BUCKETS_INCOMPLETE`）、快照未完结、日历不完整、存在 `UNCONFIRMED` 交易日归属成交，或**持有当日今仓**时当日 K 线序列未就绪/缓冲截断/当日及开盘覆盖不足（`KLINE_TODAY_BARS_MISSING` / `KLINE_OPEN_BAR_MISSING` / `KLINE_DAY_RANGE_INCOMPLETE` / `KLINE_PROTECTION_TAIL_INCOMPLETE`）时，单合约保持隔离等待并按事实内容签名增量重采（不写入业务 `day_stop`，不因暂缺证据自动平仓或误撤非策略委托）：
  - **仅缺行情的等待期限**：柜台快照、持仓、交易日历均可信且仅剩分钟行情原因时，按合约、交易日和 SDK 会话使用 30 秒单调计时。到期重新采集，仍仅缺行情时记为 `UNPROVED / MARKET_EVIDENCE_TIMEOUT`，保留缺失原因。在 DISARMED 下只预览，ARMED 接受目标后由执行生命周期管理。缺少成交量价、交易日不可证或持仓不明时继续等待柜台事实。当分钟内两种高低顺序给出不同保护结果时，记录 `UNPROVED_INTRABAR_PROTECTION_ORDER`。
  - **门禁与共享风险**：待核对的合约保留既有可信保护与撤单权限。全账户持仓清单未完整时阻断新开仓。品种上限按实际持仓合约、在途本机或外部开仓合约及本轮已分配的目标取并集，包含未配置合约。同一合约只占一个名额。
  - **热新增与跨日**：运行中 `SAVE_PARAMETERS` 拒绝仍存在在途非配置收敛单的合约热新增，新增合约以 `EVIDENCE_PENDING` 独立建立基线；连续运行跨交易日 `_roll_day` 清理旧展示元数据与失效处置授权，对无未结委托/归属冲突的旧日策略持仓及空仓合约不再延续 `ACTIVE_IN_BOOT` 基线，而是重置后由新交易日按目标 `0` 重新核对并在获得授权后清仓（仅存在未结跨日委托待核对或原生冲突的持仓保留批次回溯以支撑 `resolve_cross_day_manual` 校验，并将未封顶目标收紧至 `0` 且保持 `DISARMED`）。
  - 工作台通过普通人工平仓入口选择合约、方向、来源和数量。确认手数限制该命令累计执行量，未决子单继续占量。同一合约已有人工处置时，新处置需等待其终结。重新核对只刷新事实。
- **日内目标归并**：同一开仓目标的多次撤改子单归并为 1 次策略目标；区分 `DAILY_TARGET_LIMIT` / `NET_LOSS_STOP`（禁开新仓，不强平合法在手仓位）与已实现止盈日停。
- **`DISARMED` 等待期间**：对 `PROVED` 推算持仓执行只读增量保护复核，零自动发单/撤单。

---

## 4. 统一市场交易权限与集合竞价门禁

Runtime 按合约独立计算市场阶段与权限（`market_phase`、`can_open`、`can_close`、`can_cancel`、`continuous_matching`、`status_source`）：
- **权限来源**：优先使用可选实时交易状态（`TqApi.get_trading_status`，无商业权限或超时自动无错降级）；否则通过 `TradingCalendar.session_phase_query()` 基于权威交易日历或合约 `quote.trading_time` 推断的当日盘段（`schedule_source='INFERRED'`）+ 可信时钟 + 当前时段有效行情裁决当下开平仓与撤单权限（实时开平仓不以历史多日交易日历完整为前提），并结合柜台拒单回报修正。非配置合约无 TQ 交易日历时仅构建 `complete=False` 推断时段，严禁通过星期回退伪造 `complete=True` 或用于历史 `native_day()` 归属证明。
- **策略限制与减仓分离**：`participate_auction=False` 与 `no_open_after_open` 仅约束普通策略开仓；进入连续交易后（含开盘首分钟）立即允许收敛平仓、保护平仓与手动平仓等减仓操作。
- **集合竞价与非连续阶段**：开盘前、撮合期（开盘前最后 1 分钟）、盘中休市、停牌及收盘后禁止主动开/平仓（撮合期禁止撤单）；集合竞价申报期禁止主动开/平仓及撤单追价，仅在允许时撤销多余开仓单。市场暂不可交易时保留目标差额，恢复连续交易后自动继续。
- **拒单、退避与撤单恢复**：
  - `E_DSV_MARKET_PHASE` / `BROKER_MARKET_PHASE` 不计入收敛失败次数；柜台阶段覆写采用 `(5, 15, 30, 60)` 秒退避，并在拒单时若实时状态已为 `CONTINUOUS` 则置 `awaiting_status_transition`，需待状态切换或退避期满且有有效行情后再解除；
  - `TRANSIENT` 拒单按指数退避重试（`DEFERRED_TRANSIENT_RETRY_BACKOFF`）；结构性拒单（含 `EXCHANGE_OPEN_OR_POSITION_LIMIT`、`SELF_TRADE_PREVENTED` 等）基于原因与执行条件指纹判定是否可重算恢复，无交易权限等明确权限故障保持阻断报警；
  - 收敛撤单与非策略挂单撤单停滞于 `CALL_RETURNED` / `UNKNOWN` 时，基于单调时钟按 5 秒间隔重试至 4 次（超限时记录 `ORDER_CANCEL_TIMEOUT_EXHAUSTED`），之后每 120 秒执行恢复探测至最多 12 次总尝试；仅对实际 SDK 派发或 `E_DSV_SDK_CANCEL_RISK` 计入撤单节流冷却，遇 `E_DSV_MARKET_PHASE` 本地拒撤时回滚本次重试计数且不触发冷却；历史 `E_DSV_SDK_CANCEL_RISK` 仅保留审计，在后续人工撤单成功调用 SDK 后清除自动撤单阻断；撤单派发反馈缺省按 `UNKNOWN` fail-closed 处理。

---

## 5. 行情健康、新鲜度门禁与无效合约处理

- **行情健康状态机（`market_health.py`）**：
  - Feed 级状态分为 `HEALTHY`、`DEGRADED`、`FEED_SUSPECTED_STALLED`、`RECONNECTING`、`RESYNCHRONIZING`、`CLOCK_UNCERTAIN`、`OWNER_STALLED`，其中后五项构成 `FEED_ENTRY_BLOCKED_STATES`（投影同时发布 `MARKET_FEED_<status>` 阻断项）；单合约状态分为 `FRESH`、`STALE`、`QUIET`、`MARKET_CLOSED`、`WAITING_FIRST_QUOTE`、`INVALID_QUOTE`、`SESSION_MISMATCH`；投影透出 `age_filter_enabled` 与 `max_quote_age_seconds`。
- **开仓新鲜度与 `QUOTE_AGE` 恢复**：
  - `DsvSession._quote_fresh_for_open()` 将时间戳完整性（`SOURCE_ANOMALY`/`UNKNOWN`/`CLOCK_UNVERIFIED`，豁免 `QUOTE_LEADS_LOCAL_UTC`）与 `max_quote_age_seconds`（源时间年龄与单调静默时间 `silence_ns`）解耦校验；仅门禁新开仓（返回 `QUOTE_AGE` / `FEED_HEALTH_BLOCK`），**绝不阻断**保护平仓或撤单。
  - 未发送开仓单因 `QUOTE_REVISION_CHANGED`、`NATIVE_QUOTE_NOT_CURRENT` 或 `QUOTE_AGE` 暂缓时，不计入收敛失败且不停止持仓，保持 `AWAITING_FRESH_QUOTE` 并在收到更新且新鲜的报价后自动重试。
- **无效/过期合约校验**：
  - `configuration/rollover.py` 提供 `is_contract_expired()` 与 `filter_active_contracts()` 过滤过期或非法合约；
  - `runtime/startup_metadata.py` 启动时聚合全部无效合约（已过期、非 `FUTURE`、合约号不匹配或非法乘数）并在单次 `E_STARTUP_METADATA` 中完整列出；运行中热保存新增合约若已过期或查询失败，在 `sdk_adapter.py` 中快速失败，不空等超时。
- **可选只读辅源行情（CTP `MdApi` 旁路对照，P0–P2 已落地）**：
  - 通过可选配置 `<runtime-root>/market-data.json`（`ONLINE_TRADER_MARKET_DATA/1`，默认 `TQ_ONLY`，支持 `DUAL_OBSERVE`；`DUAL_SELECTED` 主源切换暂未开放，仍维持天勤权威）启用独立只读 CTP `MdApi` 子进程（`gateway/ctp_worker.py` + `gateway/ctp_market.py`，采用 `openctp-ctp`）；
  - Owner 侧 `dsv_runtime/market_feed.py` 每轮仅按条数与单调时间预算非阻塞排空邮箱，对 TQ 与 CTP 实施对称有界窗口匹配（按整数纳秒 UTC 解析）、分位数延迟（P50/P95/P99）与价差统计及配额有界录制（`gateway/market_feed_recorder.py`）；
  - 严格隔离：CTP 断流、溢出、崩溃或缺失**绝不**改变策略信号、订单意图、Journal 状态或现有 `FEED_ENTRY_BLOCKED_STATES` 门禁，子进程严禁创建 `TraderApi` 或访问控制管道/执行库。

---

## 6. 运行模式、维护停机与账户冷切换

- **单一衍生模式（`runtime/maintenance_policy.py`）**：基于 Owner 单线程采集的只读 `ResponsibilitySummary`（`NONE` / `ACTIVE` / `DRAINING` / `UNKNOWN`、`blockers`、`maintenance_allowed`）派生运行模式 `MONITORING` / `TRADING` / `DRAINING`，不并行维护第二套状态机。
- **无平仓维护停机（`SAFE_STOP_FOR_MAINTENANCE`）**：在 `MONITORING`（无本机活跃交易责任）下允许因 `SWITCH_ACCOUNT`、`UPDATE`、`RESTART_CONFIG` 触发无平仓安全停机，产出 `DSV_MAINTENANCE_COMPLETION/1` 回执；`shutdown.py` 的 `maintenance_stop_runtime_and_wait()` 仅核验该回执，绝不触发 `FLATTEN_THEN_STOP`。
- **账户冷切换**：切换账户时保持 Workbench 打开，后台安全退出旧账户 Runtime 后再拉起新账户 Runtime，不实现同进程 SDK 热切换。

---

## 7. 可选算法执行（Adaptive + TWAP）运行时合同

- **零静态依赖与默认关闭**：核心代码不静态导入 `optional/algo_execution/`（`online_trader_algo_execution`）；配置文件 `<runtime-root>/algo-execution.json`（`ONLINE_TRADER_ALGO_EXECUTION/1`，优先级 `EMBEDDED > STANDALONE_FILE > DEFAULT`）默认 `enabled=False`，任何配置非法、包缺失或版本不匹配（`API_VERSION != 1`）均 fail-closed 退回原生执行路径，不阻断启动或交易。
- **严格作用域与核心终审门禁（`algorithm_port.py`）**：仅允许作用于普通开仓（`ALLOWED_ALGO_CATEGORIES = {'ORDINARY_OPEN'}` 且 `entry_kind == 'NORMAL_ENTRY'`），严禁介入 `CONTINUATION_ENTRY`、`STARTUP_PLAN_B_PROVED`、`ORDINARY_REDUCE`、`PROTECTIVE_EXIT`、`SCHEDULED_CLOSE`、`GAP_EXIT`、`MANUAL_CLOSE`、`CONVERGENCE`；`validate_execution_proposal()` 强制核验 `plan_revision == target_revision`、`uncertain_qty == 0`、无撤单在途、连续交易且报价新鲜、涨跌停边界、真实 Decimal `tick_size` 对齐、`strategy_price_cap` 及 `max_child_qty >= min_order_qty` 与可执行尾单约束。
- **执行结果分流与故障隔离（`controller.py`）**：普通开仓评估明确区分 `NATIVE`（未安装/未启用/非白名单/无子单限制的 `DIRECT` 故障安全回退）、`PROPOSAL`、`WAIT`（行情/报价/在途未知或撤单等待，保持 `ALGO_MARKET_WAIT` 不回退原生也不触发原生追价撤单）与 `STOP_REMAINING`（`TWAP` 或配置 `max_child_qty` 发生计划故障、`ALGO_MAX_CHILD_BELOW_MIN_ORDER` 或无在途单的 `ALGO_REMAINDER_BELOW_MIN_ORDER` 时置 `entry_stopped=True, preserve_open_on_stop=False` 并按核心规则撤销剩余在途开仓单，完整保留已成交持仓与保护性平仓）。启用拆单算法时仅放宽普通开仓总目标与单笔上限的预检（仍严控单日开仓限额、保证金与单笔子单 `[min_order_qty, max_order_qty]`）。
- **支持算法与时钟/采样隔离**：
  - 数量调度支持 `DIRECT` 与 `TWAP`（`VWAP` / `POV` 预留并被校验拒绝）；TWAP 仅由运行时按连续可开仓时间推进 `active_elapsed_ms`，休市/集合竞价/断流自动暂停不补发脉冲；
  - Adaptive 定价支持 `PATIENT` / `NORMAL` / `AGGRESSIVE`（默认激进偏移 3 Tick，禁止缺省猜测 `tick_size = 1`），采用版本门控（`quote_version`）的时间窗口 Tick 采样，并在断线、换日、行情过期或非连续阶段重置速率基线；
  - `AlgorithmExecutionSupervisor` 实施单计划故障隔离（`faulted_plans`）与 20 ms 提案耗时告警；`AlgorithmExecutionMetricsTracker` 基于重启/计划基线统计定向滑点与成交率。

---

## 8. 异常分级、授权代际与时钟约束

- **三档 Owner 异常分类**：`TRANSIENT_DISCONNECT`（瞬时断连，保留授权代际并重连）、`PERSISTENT_DISARM`（持久故障，解除开仓权限并置 `NEEDS_REVIEW` + `recovery_required`）、`FAIL_STOP`（存储或核心不变量破坏，安全停机）。`ControlServer` 遇未预期异常关闭客户端连接并 fail-closed。
- **授权代际（`authority_generation`）**：自动 `arm=True` 绑定当前代际；人工 `STOP`/`PAUSE` 或 `PERSISTENT_DISARM` 立即作废代际防复活，瞬时断线重连保留代际。
- **交易日与时钟**：`resolve_active_trading_day()` 仅在所有作用域日历 `complete=True` 且活跃合约交易日一致时推进，冲突则 fail-closed 报 `E_DSV_SCOPE`。Standalone 长时跨日运行超出原日历/窗口覆盖时，由 Owner 按当前合约行情与 SDK 交易日历自动续展下一交易日并同步更新连接作用域（保持 `resume_entries_on_day_change=False`，换日后维持 `DISARMED`；节假日前后未确认夜盘安排仍 fail-closed）。执行器使用应用内 NTP 校准的 UTC（单调时钟推进）；校时异常时暂停新开仓，同次启动内可凭原账户原账本 UTC 锚点（最长 15 分钟）继续维护既有持仓保护，超时或重启需重新授时。
- **单轮有界调度、单一权威与进程生命周期**：
  - `ControlServer.serve()` 按 `P0/P1/P2`（事实与时钟、风险保护、账户收敛与开仓）优先、随后有界入站命令受理（25 ms 预算）与 `P3` 低优控制面异步任务（如热新增合约非阻塞元数据探测 `probe_added_contract_quotes` / `advance_pending_control_tasks`）推进，防止控制面慢任务阻塞风控；
  - `config_revision` 由 `DsvSession._state['config_revision']` 作为唯一领域权威；当前 boot 命令回执统一落盘于临时 `Journal`（不跨 boot 续跑未决交易命令），`execute_command()` 与 `WorkbenchEndpoint._receipt()` 覆盖 `COMMAND` 至 `RUNTIME_COMMAND` 的崩溃恢复窗口；
  - `RuntimeLock` 仅负责 Owner 防双开，存活探测与退出等待收敛至 `runtime-instance.json`（含 `process_started_ns`/`boot_id`/`startup_phase`）+ 进程句柄 `WaitForSingleObject` 校验；`ClockActivity` ACL 收紧为 `OW+BA+SY`（剔除 `AU`）；Named Pipe 由单一 `_PipeHandleOwner` 状态机与在途引用计数管理句柄关闭。
- **合并交易所平仓路由**：`DCE`、`CZCE`、`CFFEX`、`GFEX` 平仓路由显式启用 `historical_first_on_combined=True`，`SHFE` / `INE` 按今昨仓严格分桶路由（不静默回退错误仓位类型）。
