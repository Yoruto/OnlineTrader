# CTP + 天勤双行情源接入与交易安全设计

- 状态：**PARTIALLY_IMPLEMENTED**（P0–P2 已落地：独立只读 CTP `MdApi` 子进程、`TQ_ONLY`/`DUAL_OBSERVE` 旁路对照、对称延迟/价差统计、配额有界录制与 `MarketFeedMonitorPanel` 已合入 [architecture.md](../architecture.md)、[runtime.md](../runtime.md)、[storage.md](../storage.md) 与 [workbench.md](../workbench.md)；P3 主源切换 `DUAL_SELECTED` 与 P4 自动故障转移仍为待验收提案，未开放启用）
- 日期：2026-11-29（状态同步：2026-12-06）
- 适用路径：Standalone Trading Runtime；不改造 Legacy、Replacement 或在线 QA 边界。
- 目标：同一 Runtime 同时订阅 CTP 原生行情与 TqSdk 行情；先实现旁路采集、对照验证（已完成），再经独立验收允许主源选择与受控故障转移（待验收）。

## 1. 背景与现状

当前产品支持 TqKq 快期模拟和经 TqSdk 接入的 SimNow 模拟。两者均使用天勤行情，SimNow 的交易通道并不提供本程序的原生 CTP 行情连接。双源建设不等于增加第二套交易账户，也不等于切换到 CTP 原生交易。

| 现有入口 | 已核实事实与改造影响 |
| --- | --- |
| [gateway/simnow.py](../../src/online_trader/gateway/simnow.py) | TqAccount('simnow', ...) 与独立天勤认证；明确禁止任意交易柜台地址。保留该限制。 |
| [gateway/tqkq.py](../../src/online_trader/gateway/tqkq.py) | TqApi + TqKq；poll_updates 既推进行情也推进 SDK 交易事实。 |
| [dsv_runtime/sdk_adapter.py](../../src/online_trader/dsv_runtime/sdk_adapter.py) | get_quote、get_kline_serial(60, data_length=500)，step 默认等待上限 0.1s；_frame、_market、_observe_quote、_tick、_current_permission、send 均需要审查。当前每轮提取 Quote 最终状态，并非完整逐 Tick 消费。 |
| [dsv_runtime/runner.py](../../src/online_trader/dsv_runtime/runner.py) | DsvSession 消费市场快照及有序柜台变化；按现有 Tick 字段处理开仓、保护、日停等。 |
| [dsv_runtime/market_health.py](../../src/online_trader/dsv_runtime/market_health.py) | 现行健康判定同时使用 SDK pump、同步状态、行情时间和时钟健康。双源必须拆分观测维度而不放松原门禁。 |
| [dsv_runtime/standalone_owner.py](../../src/online_trader/dsv_runtime/standalone_owner.py) | 唯一 Owner，持有账户连接、Journal 和发送权；投影有独立捕获入口。 |
| [runtime/startup_metadata.py](../../src/online_trader/runtime/startup_metadata.py) | 天勤提供合约目录、日历、交易时段、振幅及主力参考；不能用 CTP 行情快照替代这些证据。 |
| [gateway/tqkq_dsv.py](../../src/online_trader/gateway/tqkq_dsv.py) | 含天勤原生 Quote 核对、盘口量及换月资料等路径；按实际调用链区分 Standalone 和 Legacy，不把 Legacy 检查生搬到新路径。 |

现行 [AGENTS.md](../../AGENTS.md)、[architecture.md](../architecture.md)、[runtime.md](../runtime.md) 优先于本提案。任何架构合同变更均需显式评审；尤其 AGENTS 当前禁止 SDK/下单/撤单/保护逻辑离开 Owner，若采用独立只读 CTP SDK 子进程，须先获批准并同步限定例外，不能借本设计暗改现有红线。

## 2. 目标、不变量与非目标

### 2.1 目标

1. 天勤、CTP 同时在线，独立连接状态、订阅确认、重连、时间戳和故障统计。
2. 默认天勤保持当前权威，CTP 缺失/延迟/故障不能拖慢或影响现有交易。
3. 数据可比较、可追溯；先证明真实价值，再开放 CTP 主源；切换不丢失账户责任。
4. 对流动性差、休市、集合竞价、临时停牌、断网、涨跌停、时钟跳变、回报延迟和 GUI 卡死等情况有明确边界。

### 2.2 交易不变量

- 单 Runtime、单 Owner、单 Sender、单临时 Journal 写者。行情接收器无交易权限、无账户事实写权限。
- 柜台是 Actual、资金、委托、成交唯一权威；行情只能影响策略价格输入，不能改变账户事实。
- 保持 DISARMED 零自动报撤单、authority_generation、commit-before-send、UNKNOWN 最大剩余占量、撤单未终态不释放占量、共享净退出目标、今昨仓路由和全部既有授权门禁。
- 任意时刻每个合约至多有一个生效行情源；不按字段拼接 Tick，不由两个事件消费者分别下单，不默认选择最近到达的价格。
- 行情新鲜不代表交易连接可用，不代表交易所可撮合，更不代表挂单成交。备用源不可解除账户未同步、Owner 卡死、时钟异常、停牌等阻断。
- 不要求行情连续无缺口，不宣称原生 CTP 或 TqSdk 等于逐笔交易数据。缺失数据有明确证据和处置，不能生成假行情填补。

非目标：CTP TraderApi/实盘下单接入、双账户、双策略、跨机高可用、24x7 无人值守、全市场订阅、自动重写策略规则、强制 Level-2、全量 Tick 长期入库、引入 Redis/Kafka 等中间件、升级 TqSdk 版本。

## 3. 推荐架构

```text
                     独立行情链路
  CTP MdApi ──► 只读接收器 ──► 有界非阻塞通道 ──┐
                                                │
  TqSdk Quote ──► Owner 内规范化提取 ──────────┼──► Owner 内 MarketFeedSelector
                                                │         │
                                                └──► 旁路比较/诊断
                                                          │
                                        每合约单一完整有效 Tick
                                                          ▼
  TqSdk 交易连接 ──► 账户/委托/成交事实 ───► 同一个 DsvSdkAdapter / DsvSession
  日历/合约/K线/交易状态 ──► 现有证据 ──────► 权限与策略/目标收敛
                                                          │
                                   原 Journal + Controller + SDK Sender
                                                          │
                                  只读投影 ──► View Process / Workbench
```

推荐把 CTP 接入做成可选的、仅含 MdApi 的小型接收组件；不创建 TraderApi，不触碰临时执行库、交易命令或账户会话。V1 首选经过批准的只读子进程隔离 DLL 崩溃及阻塞 Release；若不批准 AGENTS 的只读 SDK 例外，则先采用 Owner 所在进程内独立回调接收的实验方案，并明确原生 DLL 崩溃无法隔离，不能冒称已满足隔离验收。两种方案均禁止 CTP SDK 回调线程执行策略，且禁止将 TqSdk 交易 SDK 移出 Owner。无需同时维护两套产品实现。

### 3.1 线程与有界 I/O

- CTP 回调立即复制原生结构（不得保存指针），记录回调入口单调时刻、接收序号；只向有界缓存投递，禁止同步网络、磁盘、日志格式化或等待 Owner。
- 回调与发送通道分离，使用每合约 latest-slot 或有界 FIFO，控制事件与行情分开；以固定容量及溢出计数限制内存。V1 以 latest-slot 为默认，原始采样可在受限模式用 FIFO，明确被合并的更新数。
- 如果采用子进程，复用现有本机 IPC 安全边界或简单本机有界 IPC；使用独立 boot/worker_epoch，限定消息长度、协议版本、合约白名单、IPC ACL、父子身份；接收线程只更新邮箱，不调用交易逻辑；子进程无交易控制 pipe 权限，不能写运行 Journal。
- Owner 每轮非阻塞提取 CTP 快照，设固定数量/时间预算；不能因 CTP 连接、订阅、日志或队列清空阻塞。天勤 wait_update 仍按原泵逻辑推进；0.1s 只是等待上限，SDK 处理/其他工作可能更长，不做硬实时承诺。
- V1 不让辅助源事件触发额外 DsvSession.apply_round；主源启用后才让 selected_revision 参与 idle signature / skip 判定，保证有新 CTP 行情但天勤 wait_update 返回 False 时不会漏掉策略评估。无行情时保留定时器、订单回报和收盘检查。
- 不为四个合约建高吞吐分布式系统；压测证明瓶颈后再考虑更复杂的传输。

### 3.2 组件建议（名称暂定）

| 组件 | 责任 |
| --- | --- |
| gateway/market_data.py | 不依赖 Qt/交易 SDK 的不可变数据结构、规范化映射和能力描述。 |
| gateway/ctp_market.py | 可选 MdApi 封装、订阅/退订、原生字段复制、连接状态、队列与受控关闭；若子进程模式含只读 IPC。 |
| dsv_runtime/market_feed.py | Owner 内最新有效快照、每源 health、匹配比较、源选择与切换状态；不发单。 |
| sdk_adapter.py | 保留账户事实获取和 SDK send/cancel；以选中完整行情构造现有 frame，保持 round 原子性。 |
| market_health.py | 将源级、合约级、交易通道级、Owner/时钟级状态分开，输出兼容原门禁的综合结果。 |
| standalone_owner.py / standalone_projection.py | 生命周期、当前源及观测摘要只读投影；复用现有 IPC 和视图路径。 |
| configuration / runtime / desktop | 可选配置、秘密引用、订阅生命周期、工作台状态；不增加第二个交易 Owner。 |

先复用现有模块，避免为两个实现建立泛化插件平台。实际文件拆分由后续实现 PR 确定。

## 4. 行情数据合同

### 4.1 最小标准快照（提议内部 MARKET_QUOTE/1）

| 字段 | 类型/含义 |
| --- | --- |
| contract_id | 规范化交易所.合约，如 SHFE.ag2701；映射须经合约目录确认。 |
| source | TQ / CTP；不同前置实例可额外用 source_instance 区分。 |
| source_epoch, recv_seq | 每次连接/重启的新代际、源内本地接收序号；只用于本源去重/回退诊断，非交易所全局序号。 |
| trading_day, session_id | 根据既有完整日历与源原始日期核验，不盲信单字段。 |
| source_time_raw | 原始字符串/字段组，保留精度与来源；不因归一化丢失。 |
| source_time_utc, source_precision_ns | 已验证的 UTC 与有效精度；未知则 null + quality。 |
| received_mono_ns, received_utc_ns | 接收时刻与时钟质量；跨进程单调时钟需证明同域或做映射，否则不直接相减。 |
| last, day_high, day_low, bid1, ask1 | 现有策略价字段；缺失用 null，不用 0/前源值伪造。 |
| tick_size, lower_limit, upper_limit | 价格合法性字段；tick_size 来自当前版本的可信合约元数据；涨跌停由选中行情源及独立校验合同提供。 |
| bid_volume1, ask_volume1, volume, turnover, open_interest | 可选诊断及未来执行优化字段；未获权限或缺失时 null。 |
| depth | 可选 2–5 档价量，保留实际有效档数和 capability；不强制五档。 |
| candle_id, native_candle_ns | 沿用现有可信分钟 K 线身份；不是 CTP 的原生字段。 |
| quality, reject_reason, meta_revision | 来源完整性/时钟/交易时段/元数据版本；可审计。 |

货币/价格保持现有 Decimal 字符串语义；数量按字段具体口径处理（盘口手数、累计成交量和市场持仓量不可混同）。不将可选缺失当成 0，不把昨日/另一合约数据补到当前 Tick。初版内部结构不要求全量改变 runner/frame 兼容合同；先由 adapter 转回既有字段，未来变更须单独验证序列化、Journal hash、投影协议和 QA fixture。

### 4.2 原生字段映射

| 规范字段 | TqSdk Quote | CTP DepthMarketData |
| --- | --- | --- |
| last | last_price | LastPrice |
| day_high / day_low | highest / lowest | HighestPrice / LowestPrice |
| bid1 / ask1 | bid_price1 / ask_price1 | BidPrice1 / AskPrice1 |
| bid_volume1 / ask_volume1 | bid_volume1 / ask_volume1 | BidVolume1 / AskVolume1 |
| volume / turnover | volume / amount | Volume / Turnover |
| open_interest | open_interest | OpenInterest |
| upper_limit / lower_limit | upper_limit / lower_limit | UpperLimitPrice / LowerLimitPrice |
| 源时间 | datetime | ActionDay, TradingDay, UpdateTime, UpdateMillisec |
| 合约身份 | instrument_id | ExchangeID + InstrumentID（必要时目录反查） |
| tick_size | price_tick | 无对应可靠行情字段，取已验证元数据 |
| K线/日历 | get_kline_serial / get_trading_calendar | 原生 MdApi 不提供等价历史服务 |

CTP NaN、无穷、DBL_MAX 等无效哨兵、缺档与合法零量分开。价格范围、上下限、高低点关系、最小跳、交叉盘口、负量、回退按交易阶段和品种验证，不能把所有缺少对手价的涨跌停行情当成全源故障。盘口合法性继承原开仓与减仓的区别。成交量/金额单位及单双边统计先逐交易所/服务确认；未验证时禁止做严格相等判断或驱动 POV。

### 4.3 时间与顺序

- 中国期货时段使用 Asia/Shanghai、日历和明确交易日；夜盘、跨午夜、周末节假日须覆盖。CTP ActionDay/TradingDay 可能与自然日语义不一致，字段不足或矛盾时只在唯一可证的日历窗口内解析，无法证明则拒绝进入有效策略输入；不直接用本地日期补齐。
- 每源分别维护源时间水位、接收序号、代际与最后有效 Tick。旧代际/合约映射不符/明显倒序或未来时间进入诊断，不覆盖有效数据；重复时间戳仍可能有盘口变动，不仅凭时间去重。
- 接收时间不等于交易所发生时间；不得用本机到达时间替换无效源时间。使用现有 UTC 校准及单调计时；时钟异常时保留现有保护窗口及开仓阻断。
- 同源重复帧仅更新传输观测，不伪造新鲜行情；无更新/低流动性与断线区分。
- 主源选中后以 source_epoch + selected_revision + session_id 固定 round 上下文，发单前验证仍为该源及有效代际；不能以两个来源的本地序号比较先后。

## 5. 订阅、配置及生命周期

配置与交易账户解耦，但实际连接生命周期受当前 boot、操作授权和安全关停管理。V1 只允许用户配置并明确启用辅助 CTP，默认关闭；老配置无字段等价 TQ_ONLY。概念配置（非正式 schema）：

```json
{
  "market_data": {
    "mode": "TQ_ONLY",
    "preferred_source": "TQ",
    "ctp": {
      "enabled": false,
      "front_profile_id": null,
      "credential_reference": null
    }
  }
}
```

- mode 后续依次支持 TQ_ONLY、DUAL_OBSERVE、DUAL_SELECTED；自动故障转移另设显式、默认关闭的策略，不与 CTP 主源权限混用。
- 前置由受审的配置引用提供，不增加任意 CTP Trader 前置；BrokerID/InvestorID/行情口令按具体提供方要求处理并沿用本地 Vault/秘密引用，禁止明文进入 Git、命令行、IPC 日志、报告或随包公共模板。行情账号可能与交易账号不同，独立验证权限/授权。
- 启动维持原 DISARMED、账户同步及 Plan B；辅助源启动是有界异步操作，不得延迟原启动。CTP 状态 INIT → CONNECTING → LOGGING_IN → SUBSCRIBING → WAITING_FIRST_QUOTE → READY；任一步超时/拒绝 → DEGRADED/RECONNECTING；显式关闭 → STOPPED。连接成功或订阅 ACK 不代表已有有效行情。
- 重连使用有上限退避和抖动（建议 1、2、5、10、30s 上限作为初始可调值），重新登录/订阅并更换 epoch；停止重连时取消旧代际事件。前置不可用不阻断 TQ_ONLY/DUAL_OBSERVE。
- 两源订阅同一配置合约集，另包括柜台有仓/活动委托的非配置合约（保护需要）；由 Owner 已有事实推导，禁止行情接收器自行决定清仓/增删策略配置。换月主连参考继续由天勤提供；原生 CTP 只订阅可识别真实合约，不能用 KQ.m@ 等合成代码下单。
- 动态添加/删除按现有保存事务与订阅代际处理。辅助源订阅失败不应让已可用天勤的配置保存失败；若 CTP 是选定源，该合约不得新开仓，保留既有保护和必要订阅。删除有仓/在途合约不能停止必要保护行情。
- 停止策略不等于关闭行情；Runtime 已启动且 DISARMED 时仍可观测。切换账号/退出/更新遵循现有责任摘要、停止/平仓与退出门禁，旧 boot worker 有界停止、释放资源、必要时仅终止只读子进程；不能借行情故障提前释放交易责任。
- CTP SDK 版本/Windows x64、Python 绑定与 ABI、DLL 签名/哈希、供应商许可、行情授权、是否允许同时登录等先做验证。遵守 AGENTS 不导入既有 vnpy/V7/DSV 原版运行环境；不未经确认新增依赖或分发 DLL。

## 6. 双源对照与健康判定

### 6.1 对照不是裁决

为每合约保留每源有界最近观测窗口；仅匹配交易日、session、合约及可比的源时间。考虑不同精度/聚合方式，可用 0–500ms 容差作初始实验参数，但优先唯一源时间匹配并核对累计量/字段有效性；多候选、不同时间或统计口径未验证标记 UNMATCHED / AMBIGUOUS / NOT_COMPARABLE，不能算差错。对照计算只消费复制值，不读取其他线程 SDK 对象。

记录 matched_count、unmatched_count、ambiguity、价格差跳数、累计量差、接收时间差（同一可证时钟域）、每源源时间延迟、最后新鲜时间、重连/丢弃/合并计数、Owner 消费滞后。只对已匹配样本统计领先率/P50/P95/P99；样本偏差、样本数和窗口同时展示。两源可能共享交易所或基础网络，双源不构成独立事实证明。

初始观测阈值建议：连续 3 个可比更新存在明显价格差异或同源在连续交易超过既有 max_quote_age_seconds 时记录告警；差异跳数、持续时间及开盘宽限应使用实测校准，不作为 V1 交易门禁。盘口变化可在相邻快照自然不同，不要求 100% 相等；不得把高差值直接判定为某一源造假或出错。

### 6.2 健康分层

| 层 | 典型状态 | 作用 |
| --- | --- | --- |
| 源连接 | CONNECTING / READY / DEGRADED / DISCONNECTED / STOPPED | 传输能力，不代表新鲜性。 |
| 每源每合约 | FRESH / QUIET / STALE / WAITING_FIRST_QUOTE / INVALID / SESSION_MISMATCH / MARKET_CLOSED | 行情质量与时段；QUIET 不豁免年龄门禁。 |
| 选中行情 | VALID / WAITING / STALE / CONFLICT / SWITCH_PENDING | 单合约的策略价格可用性。 |
| 交易事实 | 现有 broker_connected、complete、synchronized | 唯一柜台事实与发送授权。 |
| Owner/时钟 | 现有 OWNER_STALLED、CLOCK_UNCERTAIN、保护窗口 | 任何行情源均不能覆盖此门禁。 |
| 市场阶段 | 现有 market_permission、status_source | 是否允许开/平/撤，独立于接收状态。 |

现有全局 feed_entry_blocked 不能简单改成 TQ 或 CTP 任一在线即放行。V1 原综合状态完全不变，仅增加辅助健康投影；V3 才将选中源新鲜度接入原单合约/全局健康逻辑，同时保留 SDK pump、账户同步、时钟和市场权限阻断。TqSdk 的交易泵异常在 TQ 行情辅助化后仍属于硬门禁。若日历/交易状态缺证，按既有 fail-closed，不凭 CTP Tick 推断连续撮合。

## 7. 主源选择与切换协议

### 7.1 默认策略

- V1/V2：固定 TQ 权威，CTP 只观察（包括不可比/故障），任何影子事件不能改变策略、报撤单、保护、账本或原门禁。
- V3：用户在 DISARMED 且经现有维护/责任许可后可选择优先源；初期全配置采用同一首选源，实际可用性按合约独立判断。选择不表示自动启用策略；权限重建仍走当前命令流程。
- V4：自动故障转移仅在单独评审、验收、用户启用后开放。初期按合约切换，其他正常合约不受牵连；同一合约整帧使用同一个源。保持优先源配置和实际生效源分别记录；恢复优先源不立即抢回，默认等待用户确认或下一安全时段，避免反复切换。
- 不采用双源确认才下单（增加延迟且两源未必同一快照），不采用最快包胜出、不做字段级拼接、不对两源价格取平均。

### 7.2 切换状态机（未来 V4）

ACTIVE(primary) → SUSPECTED → SWITCH_PENDING → BASELINE_CHECK → ACTIVE(backup) 或 WAIT_VALID_QUOTE；任何阶段若账户同步/时钟/市场权限失败则保持原相应阻断。

1. 主源明确断线、会话不符、持续超龄或不可恢复无效时进入待切换；仅辅源先到一帧、价格不同、主源低流动性都不是充分条件。
2. 限制该合约新开仓，保留原保护、退出目标、柜台同步、允许的撤单和订单核对。保护平仓不能被“等待双方确认”人为拖延；只有满足原合法价、交易阶段及权限门禁的有效选中行情才可发送。
3. 候选源必须同一真实合约/交易日/时段、有效元数据、可信时间、合法价格且具备策略必需字段。自动切换建议要求至少两个连续有效新快照且无回退；保护紧急场景是否允许单快照切换应单独验收，不在本设计默认放宽。
4. 比对源时间水位：候选源不得无故回退到已消费事件之前；不能证明连续覆盖时记录 gap。不能靠改时间戳绕过检查。候选价与此前价不同并不等于错误；持续可比异常未能归因时阻止新开仓并提示人工复核。
5. 切换只在 Owner round 边界原子完成。冻结候选完整快照和 selected_generation，确认当前 boot、profile revision、authority_generation 未变化。重新评估保护与目标差额，发单前验证同一选择代际；未发送效果按现有未尝试语义处理，已可能发送的效果仍保留 UNKNOWN 占量。
6. 保存 source_change 事件及前后水位/原因/间隙。不得重置日高低、止盈止损、peak、half_stage、日停、开仓计数、冷却、收盘时间、目标、在途子单、撤单待确认、临时 Journal 或授权代际。不存在足够证据时走现行数据间隙/保护恢复规则；不得用历史 Tick 补发过时开仓指令。
7. 切换成功后，只有全部现有开仓/保护条件满足才能继续。建议回切需稳定观察窗口（初始实验建议 30s）及无待复核状态，默认不自动回切；所有阈值需实测验证后固化，不承诺无缝无损。

### 7.3 极端场景

| 场景 | V1/V2 | V3/V4 目标 |
| --- | --- | --- |
| CTP 崩溃、断网、权限不足 | 天勤正常交易；旁路降级 | 若 CTP 选中，禁止其无效行情驱动新单；按受控规则切换/等待。 |
| 天勤行情滞后但交易泵/柜台同步正常 | 原门禁不变 | CTP 有效可继续提供策略价，但必须验证 SDK 内部交易/风控依赖。 |
| 天勤交易断开/同步不完整 | 禁止未经授权发送，保持责任 | CTP 再新也不能放行；SDK 继续原重连核对。 |
| 双源断线 | 保留原阻断 | 不使用超龄/伪造报价；保留目标和在途占量，持续可行核对。 |
| 涨停/跌停、对手盘无量 | 原逻辑 | 不因另一源旧对手价而伪造流动性；限价合法但可能不成交。 |
| 集合竞价、休市、临时停牌 | 原权限门禁 | 行情到达不能覆盖市场阶段；可撤时按原规则撤单。 |
| 未收到委托/成交回报 | 原 UNKNOWN | 切换不等于未成交/撤单成功，不重复报单。 |
| Owner 卡住、Qt 卡住 | 保持现有观测 | 独立记录接收与消费滞后；不能由接收器代替 Owner 自动下单。 |
| 单合约低流动性或无 Tick | 原门禁 | 不仅凭静默认定全源故障；其他合约继续，缺价合约单独处理。 |
| 接近收盘时发生断流 | 保留现有强平责任 | 时钟定时器仍触发目标；有效价格、交易权限恢复后继续处理；不能保证最终成交。 |

## 8. 当前架构必须补齐的真实耦合点

这里不是简单替换 get_quote()，必须逐项核查：

1. _observe_quote / _market / _tick：统一选中行情读取，原生时间校验和时段覆盖保留；对未配置但有仓合约、故障只读 hold、动态订阅、日历续展及 readiness 路径使用明确来源，不遗漏。
2. step / _can_skip_idle_round / _idle_state_signature：V1 保持原调度；主源启用时 selected_revision 变化必须进入有效 round，不靠天勤行情变动触发 CTP 策略；不能减少交易泵频率。
3. send：现有代码读取 dispatch_market，校验 legal_price、market_permission、calendar_session_id、live_quote.datetime 与选定 Tick，必要时重验原生最新价格和年龄。V3 需将选中行情的代际、身份、当前快照、合法价及原有时间限制一致地重验；不再用 TQ 原生时间戳与 CTP Tick 强行相等，也不能直接删除价格变化检查。发送意图若过期，按原有合同确认未尝试才允许释放占量；否则 UNKNOWN。
4. _current_permission / trading status：天勤实时交易状态（可选）及完整日历仍有独立权威；CTP 行情回调不是交易状态。原市场阶段、开平撤权限和拒单修正保持。
5. Plan B / minute Kline / day rollover：天勤分钟 K 线、历史资料、交易日历、合约乘数及最小跳继续保留。实时 CTP 价格与天勤分钟身份必须同一合约、时段及分钟；不能把尚未确认的 candle_id 伪造出来，不能用不完整历史重建错误保护。TQ 历史/日历不可用时按现有缺证行为，CTP 不自动替代。CTP 主源不意味着软件完全脱离天勤。
6. display_market_details / projection_market_snapshot：显示选中最新价并显式标记来源；主力、保证金参考、历史图仍标注天勤，不能在价格列拼接旧 TQ 价或将快照陈旧误报成行情滞后。
7. TqKq / SimNow SDK 内部行为：TqSdk insert_order 和订单回报依赖 wait_update；模拟撮合、SDK 风控或交易状态可能依赖自身 TQ 行情。必须用锁定版本分别验证 CTP 价能合法驱动订单而不放松 SDK 检查；天勤行情缺失时仅 CTP 正常未必能完成模拟交易。未证明兼容的账户类型不得开放该模式。
8. 旧路径、测试框架、合约 metadata/配置合同：核查各调用路径而不扩大 Legacy 修改面。改 schema 或资源合同时同步正式文档和静态守卫，必要时更新 qa/test_manifest.json；不修改业务规则以适应新数据源。

## 9. 诊断、日志与 UI

- Workbench 最小新增显示：当前行情来源、TQ/CTP 连接状态及最后有效时间、选中源延迟、交易连接/同步状态。默认仍用既有工作台刷新节奏，不按 Tick 刷 Qt；详情放日志和诊断区，禁止同步阻塞读取大量文件。
- 复用现有只读投影与诊断通道；不增加交易控制端点。每源/合约计数在内存维护，按节流间隔输出摘要（建议 10s，状态转移即时但限频），不为每个 Tick 同步落盘。
- 建议事件名（未注册正式错误码）：MD_SOURCE_STATE_CHANGED、MD_SUBSCRIBE_REJECTED、MD_QUOTE_INVALID、MD_COMPARE_SUMMARY、MD_QUEUE_OVERFLOW、MD_SOURCE_SWITCH_PENDING、MD_SOURCE_SWITCHED、MD_SOURCE_SWITCH_REJECTED。附 boot、source、epoch、contract、session、原因、质量、时间、队列丢弃、选择代际；不带账号口令、完整前置秘密或原生未脱敏异常。
- 复用退出/收盘诊断上报，best-effort，不要求断电后完整；原始 Tick 默认不上传、不进入 account-history.db 或临时执行 Journal。可在获准的有限研究窗口保存独立、有界、可轮转的双源原始数据文件及丢弃计数，单独定义保留期限、访问权限和供应商数据许可。
- 建议初始容量预算：按 4–16 个合约、单源每合约 2–10 更新/s 估算测试负载（不宣称实际行情频率）。先用有限内存缓存；原始录制默认关闭，启用后限制磁盘配额与时间窗。采集开销、Owner P95/P99 gap、UI 响应与基线对照。

## 10. 实施拆分与准入

| 阶段 / 独立 PR | 交付 | 准入 / 验收 |
| --- | --- | --- |
| P0 依赖/合同评审 | 核实 CTP 接入权限、SDK 版本和分发许可；选定只读进程边界；明确账户兼容矩阵 | 无交易代码变化；原生接入、安全与许可方案经批准。 |
| P1 统一快照与观察模式 | TQ 原输出等价映射、CTP 可选旁路、只读配置/生命周期、最小健康投影 | TQ_ONLY 与原方案逐轮交易可观察行为等价；CTP 缺失、崩溃、洪泛、关闭不影响现有行为。 |
| P2 双源验证 | 可比匹配、延迟与缺失诊断、受限录制、回放 fixture 方案 | 在授权下至少 3 个完整交易日（含夜盘；若无法覆盖节假日/停牌用明确标注的离线注入），覆盖当前配置合约及不同交易所样本；提供匹配率、未匹配原因、延迟分位、CPU/内存/Owner gap、断流表现。 |
| P3 主源可选 | Owner selected quote、发单前同源复核、idle 调度、权限/账户兼容、DISARMED 下受控选择 | 按账户类型验证 SDK 撮合/风控依赖；保护与账户不变量通过；不自动切换。若 SDK 无法在缺失 TQ 行情时正常交易，明确能力限制。 |
| P4 受控故障转移（可选） | 原子切换、代际、保护优先、回切防抖、切换诊断 | 故障矩阵和独立实包验收；默认关闭；未达标保留 P3，不为自动切换牺牲安全。 |

推荐先批准 P0–P2，不把 P3/P4 当成必做功能。是否需要 CTP 主源或自动切换，由真实采样证明；如果两者延迟相近且故障高度相关，旁路诊断本身已经是有价值的终点。暂不承诺交付时间或 CTP 更快。

## 11. 验证计划（仅计划，须另行授权）

遵循 [testing.md](../testing.md) 与 AGENTS：不在本 PR 新增、修改或运行测试，不连接模拟或实盘，不打包。后续获得授权再复用 Unit、TradingE2E、FaultE2E、StatefulE2E、DesktopE2E、ReleaseGate；在线和最终制品分别验收。

| 验证组 | 必须覆盖 |
| --- | --- |
| 字段/时间 | 两源同合约、夜盘跨日、节假日前后、精度差、ActionDay 缺失、DBL_MAX、NaN、无盘口、涨跌停、成交量重置、重复戳不同值、旧 epoch 与倒序。 |
| 源接入 | 订阅 ACK 无 Tick、部分合约失败、断线/重连、失效 DLL、异常退出、退出阻塞、旧 worker 迟到、授权失效、热增删、非配置有仓合约。 |
| 队列与性能 | 人工洪泛 100 更新/s/合约的压力场景（非真实频率声明）、IPC 堵塞、队列满、磁盘慢、Owner 停顿、UI 日志打开；内存有界且丢弃可见。 |
| 行为等价 | 同 TQ fixture、同订单回报/时间/配置，比较 TQ_ONLY 与 DUAL_OBSERVE 的策略目标、订单意图、Journal 关键事实、权限、保护及在途数量（剔除明确新增诊断、时间/ID非确定性字段）。 |
| 主源/切换 | CTP 新行情而 TQ 泵无更新、发单前源变化、候选倒退、缺分钟身份、跨时段、重连旧帧、同源抖动、重复切换、切换时 STOP/参数变化、不同源日高低/累计量不一致。 |
| 执行安全 | 交易连接断流、等待回单、部分成交、UNKNOWN、撤单未终态、手动仓变动、同向多仓/反向仓、收盘强平、移动/半仓/全仓止盈止损、账户未同步及停牌。 |
| 现场/实包 | 经授权的真实行情双源订阅、Windows x64 安装/便携版、DLL缺失兼容、登录重连、退出及更新；分别验证 TqKq/SimNow，禁止宣称实盘交易已验收。 |

关键断言：V1 辅源故障导致的额外交易意图数 = 0；DISARMED 自动报撤单数 = 0；跨源重复发送、UNKNOWN 提前释放、未终态撤单后重复占量、无有效交易权限发送均 = 0；无效/过时帧不得成为有效价格。P3/P4 还须证明保护状态、日内计数及收盘责任不因切换重置。

建议 P1 性能门禁（待基准确认，非既有 SLA）：与同机器同负载 TQ_ONLY 比较，Owner pump gap P99 增量不超过 20ms、无新增 >1.5s 的 Owner stall、辅助源异常不造成全局门禁变化；超标查明原因再合并。记录样本数、负载、版本、硬件、测量位置；若环境不可比则标 NOT_RUN 而非通过。任何性能目标都不得以跳过交易事实/保护处理实现。

证据报告需完整候选 SHA、入口、SDK/DLL 版本、授权范围、机器/网络/时钟质量、源能力、fixture/场景、PASS/FAIL/SKIP/NOT_RUN。真实行情记录及敏感信息按许可脱敏；离线不等同现场、现场不等同最终制品。

## 12. 回滚、交付与待决策

- TQ_ONLY 默认不导入 CTP DLL、不启动辅助接收器，保留旧配置可用和现有天勤行为；辅助失败可独立禁用。V3/P4 回滚须在现有维护门禁允许时执行，不在持仓保护/在途责任中强制重置；不改变账本格式或跨 boot 交接。
- 打包时只有许可/校验通过才随包分发原生组件；按 [delivery.md](../delivery.md) 保留配置完整性与更新载荷边界，程序更新不能覆盖用户配置。禁用功能仍须验证无 DLL 情况能启动。诊断脱敏见 [diagnostics.md](../diagnostics.md)。
- 需要评审：是否批准独立只读 SDK 子进程的限定例外；CTP 行情服务商/模拟或实盘行情权限及 SDK 版本；是否允许本地原始采样及保留期限；P2 采样阈值；各账户主源可用性；是否真正需要自动故障转移。
- 本方案未实际测量 CTP/TQ 的频率、延迟、行情深度、跨源一致性及故障独立性。公开 API 文档说明接口形态，不代表本项目锁定 SDK 或具体账户具备所有能力。实现 PR 必须按实际前置及 SDK 头文件复核。

## 13. 参考资料

- [天勤 TqSdk：核心 API](https://doc.shinnytech.com/tqsdk/latest/reference/tqsdk.api.html)：Quote 引用随 wait_update 更新。
- [天勤 TqSdk：策略程序结构](https://doc.shinnytech.com/tqsdk/latest/usage/framework.html)：交易命令及业务更新依赖 SDK pump。
- [天勤 TqSdk：与 CTP 接口的差别](https://doc.shinnytech.com/tqsdk/latest/advanced/for_ctp_user.html)：引用对象与数据更新模型。
- [CTP 客户端开发指南（公开镜像）](https://github.com/ctp-api/CTP-Quantitative-Trading/blob/main/CTP%20Client%20Development%20Guide.md)：MdApi 登录、订阅应答与 OnRtnDepthMarketData 回调；以最终批准的原生 SDK 头文件及供应商文档为准。

结论：先证明“双行情源同时在线、辅助源完全隔离、可比较”的价值，再逐步开放 CTP 驱动价格决策。始终保留一个策略、一个账户事实来源、一个订单发送者及一个执行账本。
