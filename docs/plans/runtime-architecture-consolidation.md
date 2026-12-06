# Runtime 架构收敛 RFC：控制面、执行面、IPC 与生命周期权威

- **状态**：已评审修订（对照 `HEAD@a332a5e` 校正事实与合同边界），按分阶段计划推进实施
- **日期**：2026-12-06（原稿 2026-12-05）
- **基线**：main @ a332a5e（原稿 `67dc947`，已包含 `7f0dd0d` 本机当日人工来源）
- **范围**：架构设计与迁移计划；本 RFC 不修改运行行为
- **关联问题**：P1-1 Named Pipe 句柄生命周期；P1-2 Runtime Mutex 探测；P1-3 Owner 同步长任务与回执；临时 Journal 刷盘策略；更新器启动锁与窗口唤醒；常规版/便携版凭证后端分叉

---

## 1. 摘要与核心判断

近期发现的问题表面上分布在 named_pipe.py、instance.py、standalone_owner.py、sdk_subscriptions.py、journal.py、update_install.py 和凭证配置模块中，但它们并非同一类局部编码错误。

更深层的共同问题是：**系统没有始终按“谁拥有状态、谁拥有句柄、谁负责等待、谁可以阻塞、谁对结果负责”来划分边界。** 于是不同模块分别用 Mutex、同步 RPC、线程锁、临时数据库、兼容适配器解决局部问题，最终形成跨模块的竞态和多份权威。

本 RFC 将问题归纳为四个架构根因：

1. **控制面长任务进入执行面同步调用链**：配置保存、元数据拉取、日历查询等操作与 Owner 交易主循环争用同一执行线程。
2. **IPC 句柄缺少单一生命周期所有者**：多个线程直接操作同一个 Win32 OVERLAPPED 句柄，Python 层的锁并不能完整表达内核 I/O 的生命周期。
3. **排他锁被混用为存活探针、退出通知和窗口激活机制**：互斥、发现、等待和激活四种语义相互污染。
4. **演进兼容层形成多轨权威**：不同运行路径、回执、凭证后端、配置回滚和持久化策略的责任边界没有完全收敛。

**目标不是推倒重写，也不是把所有模块改成异步。** 目标是让每类状态只有一个权威、每类资源只有一个生命周期所有者、交易主循环只执行有界工作，并让慢任务的等待与失败不再阻塞风控。

### 1.1 本 RFC 不作出的决定

以下方案不能仅凭当前问题直接定案，必须经过原型或故障注入验证：

- 不预先决定必须采用 asyncio ProactorEventLoop；专用 IOCP 线程/事件循环也可能更简单可靠。
- 不承诺任何 SQLite 提交都能硬性小于 5ms；磁盘同步存在操作系统和硬件延迟。
- 不直接把临时 Journal 的 synchronous=FULL 改为 NORMAL。
- 不直接删除 Legacy Kernel；先明确生产路径和维护/迁移路径的边界。
- 不默认用 Windows Credential Manager 替代所有便携版凭证场景；需要先确定便携版的安全与迁移合同。

---

## 2. 当前实现观察与证据边界

以下观察以本 RFC 基线源码为准。这里区分“源码已确认的事实”和“需要专项验证的后果”，避免把竞态假设写成必然发生的事故。

| 领域 | 当前源码观察 | 需要解决的架构问题 |
| --- | --- | --- |
| Owner 命令处理 | `ControlServer.serve()` 运行在 Owner 主线程；`StandaloneDsvOwner.execute_command()` 同步调用领域命令：`SAVE_DSV_PARAMETERS` 进入 `_save_parameters()` / `prepare_added_contracts()` 及提交后 `api.get_kline_serial()`；`MANUAL_OPEN`、`RECONCILE`、`REFRESH_STARTUP_EVIDENCE`、`CLOSE_ACCOUNT_INVENTORY`、`RESOLVE_CROSS_DAY_ORDERS` 均同步调用 `step(..., force_full_round=True)`。 | 命令受理与慢任务执行没有完全分离。 |
| 新增合约准备 | `read_added_contract_quotes()` 有最长约 5 秒的等待循环；`merge_added_calendar()` 会同步调用 `get_trading_calendar()`（无超时）。 | 元数据等待和日历查询占用 Owner 主线程。 |
| Workbench RPC | `WorkbenchEndpoint` 使用 5 秒 `StatusClient` 超时，且在 View Process 中直接以 SQLite `?mode=ro` 读取 Owner 临时 `ledger.db` 查询 `RUNTIME_COMMAND` 回执与 `DSV_PARAMETERS_SAVED` 事件。 | 客户端超时不代表服务端副作用已取消；View Process 直读临时库形成隐蔽耦合。 |
| 命令回执 | Owner 先调用领域命令，再调用 record_runtime_command_receipt() 写 RUNTIME_COMMAND 回执。 | 领域状态提交与外层运行时回执不是同一个事务边界。 |
| Named Pipe | PipeConnection.close() 通过 CancelIoEx 后立即 CloseHandle；发送、接收与关闭使用不同锁。 | 线程锁没有统一管理在途 OVERLAPPED 操作和句柄关闭。 |
| Pipe Listener | accept() 持有 _accept_lock；close() 不持有该锁，且 accept 过程中会移交旧句柄并创建预留实例。 | Listener 关闭、连接移交和新实例创建之间存在并发窗口。 |
| Runtime Mutex | runtime_owner_exists() 通过创建 RuntimeLock 来探测；该操作本身会尝试取得同一命名 Mutex。 | 探测代码参与了被探测的互斥竞争。 |
| 退出等待 | `shutdown.py` 已有基于 PID、进程创建时间和 `WaitForSingleObject` 的等待能力；但 `_wait_runtime_exit()` 调用 `wait_pid_exit()` 时漏传 `expected_started_ns`，`wait_pid_exit()` 内部又二次按 PID 查创建时间（轻微 TOCTOU），且退出确认与 `runtime_bootstrap.py` / `client.py` 仍周期调用 `runtime_owner_exists()` 抢锁探测；`runtime-instance.json` 尚未记录进程创建时间、`boot_id` 与启动阶段。 | 已有进程句柄能力没有成为唯一退出通知路径。 |
| Clock Gate ACL | ClockActivity 当前 Gate/Event 安全描述符包含 AU（Authenticated Users）完全控制权限。 | 共享主机上的其他已认证用户可能影响时钟维护门禁。 |
| Runtime 锁 ACL | AccountLock 已使用 Owner Rights + SYSTEM 的 ACL。 | 不应把 Clock Gate 的 ACL 问题错误扩大成“所有 Mutex ACL 都不安全”。 |
| 临时 Journal | RuntimeSessionStorage 为每次 Runtime boot 创建 TemporaryDirectory；Journal 使用 WAL 与 synchronous=FULL。 | “临时、仅当次 boot”与“每次提交都要求强持久化”的故障模型需要明确。 |
| 更新启动锁 | `launch_managed()` 在 `launcher_lock()` 作用域内执行更新检查/切换、拉起子进程，并直接调用 `process.wait()` 直至子 Workbench 进程退出（全生命周期持锁）；`WorkbenchActivationServer` / `request_existing_workbench()`（Qt `QLocalServer`）虽已存在，但 `release/entry.py` 先抢锁再激活，且 `managed_bootstrap()` 捕获 `E_INSTANCE_EXISTS` 后漏调激活；另外 `ready` 超时回滚 `active.json` 时未恢复兼容包改写的 `runtime/OnlineTrader-parameters.json`。 | 更新互斥与已有 Workbench 的窗口激活不应竞争同一个全生命周期锁。 |
| 凭证后端 | 常规 AccountStore 默认使用 Windows Credential Manager；PortableAccountStore 则通过 _ConfiguredCredentials 从便携目录的 private 配置载入凭证。 | 两种部署形态具有不同的凭证存储与安全假设。 |

### 2.1 需要避免的误读

1. **不能把客户端 5 秒超时解释成服务端命令失败。** 当前同步调用可能在客户端超时后继续执行。
2. **不能仅通过给 PipeListener.close() 加一把锁来修复关闭竞态。** accept() 可能正持锁等待连接；如果关闭必须等这把锁，关闭方就可能失去及时取消阻塞 I/O 的能力。
3. **OpenMutexW 打开成功不等于 Mutex 当前仍被 Owner 持有。** 内核对象存在与线程当前拥有 Mutex 是不同语义；如果其他进程仍持有对象句柄，对象可能在原 Owner 退出后继续存在。
4. **进程句柄等待不是从零开始。** 当前已有 PID/创建时间校验与进程等待函数，真正需要收敛的是发现、退出确认和异常回退路径。
5. **synchronous=FULL 不能仅因目录是临时目录就降级。** 在明确“提交成功后是否允许立即向柜台发送”及崩溃恢复合同前，降低同步级别可能削弱 commit-before-send 的持久化保证。
6. **SimNow 的交易登录与行情登录是业务上两组凭证，不等于凭证存储层应该存在两套实现。** 本 RFC 所说的凭证模型分叉，主要指常规 Vault 与便携版 private 文件后端。

---

## 3. 根因一：控制面长任务进入执行面同步调用链

### 3.1 根因说明

当前 Owner 同时承担：

- 唯一 SDK 连接与交易发送权；
- 策略评估、订单风险、持仓收敛和保护状态机；
- IPC 命令处理；
- 参数保存及配置生效；
- 部分需要等待 SDK 更新或拉取日历的元数据准备。

这使得控制面命令可以在 Owner 当前调用栈内执行网络/SDK 等待。控制面操作的耗时分布与执行面要求不匹配：

- 控制面允许用户等待、重试、查看进度；
- 执行面需要持续推进行情、订单回报、止损、撤单和保护性平仓；
- 客户端 RPC 超时只能结束客户端等待，不能自动撤销 Owner 已经开始的副作用。

因此，新增合约只是当前暴露出的一个实例。未来全量对账、跨日恢复、历史补拉、参数迁移、账户切换等慢操作都可能重现相同问题。

### 3.2 目标：Desired State + 有界 Owner 调度

将“用户请求某件事”与“Owner 已经完成这件事”拆成两个不同状态。

建议的命令流：

~~~text
Workbench
   │
   ▼
Command Admission
   │  校验协议、身份、权限、参数、command_id
   ▼
Durable Command Record
   │  ACCEPTED（仅表示已可靠受理）
   ▼
Bounded Owner Mailbox / Scheduler
   │
   ▼
StandaloneDsvOwner
   │  在 Owner 线程内推进领域状态
   ▼
DsvSession / Execution Journal
   │
   ▼
Command Receipt / Read-only Projection
~~~

#### 命令状态建议

| 状态 | 含义 | 对用户的解释 |
| --- | --- | --- |
| RECEIVED | IPC 层已收到请求，尚未证明已持久化。 | 请求已到达，不代表已受理。 |
| ACCEPTED | 命令及幂等身份已可靠记录，进入待处理队列。 | 已受理，正在处理。 |
| APPLYING | Owner 已开始执行该命令。 | 正在应用。 |
| COMMITTED | 领域状态变更已提交，但后续异步工作或柜台确认尚未结束。 | 状态已提交，最终效果仍待确认。 |
| SUCCEEDED | 命令定义的完成条件已满足。 | 操作完成。 |
| FAILED | 能证明命令未完成，且错误原因明确。 | 操作失败，可按原因处理。 |
| UNKNOWN | 可能已经产生外部副作用，但缺少足够证据判定结果。 | 结果待核对，禁止盲目重试。 |
| CANCELLED | 在副作用发生前成功取消。 | 操作已取消。 |

状态机不要求每条命令都经历所有状态。纯本地、无慢 I/O 的命令可以快速完成；热新增合约等操作则进入异步准备状态。

### 3.3 命令受理和幂等合同

1. 每个命令使用稳定的 command_id 和规范化 payload_hash。
2. 相同 ID、相同 payload 的重试返回已有状态，不重复执行。
3. 相同 ID、不同 payload 必须拒绝，不能覆盖原命令。
4. 客户端超时只代表没有及时收到响应；客户端应通过 command_id 查询状态，而不是生成新 ID 盲目重发。
5. ACCEPTED 必须有明确的持久化含义。若受理记录尚未提交，只能返回 RECEIVED，不能提前声称可靠受理。
6. 外部柜台副作用不可能与本地 SQLite 事务组成真正的原子事务。继续坚持 commit-before-send、UNKNOWN 保守占量和柜台事实核对；不能宣称通过合并 SQLite 事务就获得了端到端 exactly-once。

### 3.4 单一命令权威与回执事务

需要收敛的不是简单地把两次 SQL 放进一个函数，而是明确唯一命令状态权威：

- command_id、payload hash、受理状态、执行状态和最终回执只能有一个权威记录。
- 配置 revision 只能由已提交的配置状态派生；Owner 外层不能再独立维护一份可自行递增的权威版本。
- 领域状态提交和命令状态推进必须有明确的原子边界。
- 如果命令账本与执行 Journal 因线程隔离必须分库，必须使用可恢复的关联事件/Inbox-Outbox 协议，明确提交顺序、重复消费规则和崩溃恢复方式；不能依赖“先调用领域命令，再补写另一张回执表”的隐式顺序。
- 对发送委托、撤单等外部副作用，完成状态必须以柜台事实为准，不能因为本地函数返回就一律标记成功。

**建议目标**：优先让 DsvSession 成为领域状态和配置 revision 的唯一权威；命令入口只负责受理与查询，Owner Scheduler 负责推进执行。物理上是否使用同一个 SQLite 文件，应由线程所有权和故障恢复设计决定，而不是为了追求“单库”而破坏单写者原则。

### 3.5 Owner 主循环优先级与预算

建议将每轮 Owner 工作明确分层：

1. **P0：事实与时钟推进**——消费必要 SDK 事件、更新订单/成交/持仓事实、校验可信时钟和市场状态。
2. **P0：风险保护**——止损、移动止盈、保护性平仓、收盘责任、必要撤单与风险收缩。
3. **P1：账户收敛**——处理目标持仓差额、外部委托占量和已安排的撤单。
4. **P2：普通策略开仓**——必须在前述风险和权限检查之后。
5. **P3：低优先异步工作**——热新增合约准备、日历扩展、历史同步、只读投影、诊断和非关键清理。

每轮应有明确的最大处理数量、时间预算和可延后条件；队列满时必须有明确拒绝/合并策略，不能无限堆积。

特别注意：

- 不应把整个 Owner round 简单设为“超过 100ms 就失败”。当前 SDK pump 本身可能有等待上限，必须分别统计 SDK 等待、事实处理、风险计算、持久化和辅助工作。
- 5ms 可以作为纯本地参数校验/入队路径的优化目标，但**不能作为含 SQLite 强持久化提交的硬实时承诺**。应按 P50/P95/P99 测量并设置可验证预算。
- 禁止在命令处理路径执行无界网络等待、同步历史查询、长时间轮询和大批量磁盘操作。
- TqSdk 对象是否线程安全、是否要求固定线程调用必须遵守现有 SDK 约束。不能为了“异步”就把同一个 API 对象随意交给后台线程。
- 新增合约可先登记为 PENDING_METADATA，由受预算约束的准备状态机逐步完成 quote、乘数和日历校验；元数据未就绪前不参与策略开仓。若 SDK 的日历 API 本身无法分段或设置超时，再评估独立只读元数据连接，不能默认并发调用当前交易连接。

### 3.6 临时 Journal 的刷盘策略必须单独决策

当前运行库在每次 boot 创建临时目录，而 Journal 使用 WAL + synchronous=FULL。这不应被简单归类为“临时库所以没必要 fsync”。

必须先回答：

1. commit-before-send 要求覆盖哪些故障：线程异常、进程崩溃、系统掉电、磁盘故障，还是只要求同一进程内顺序正确？
2. 进程崩溃后，下一次启动是否会读取旧 boot Journal？如果不会，旧 Journal 的持久化成本究竟保护了什么？
3. 新 boot 依赖柜台事实重建时，如何证明上一 boot 的 SEND_POSSIBLE/UNKNOWN 不会被错误地当作“未发送”？
4. 临时目录正常退出清理、异常退出残留、系统重启清理和诊断保留分别是什么合同？
5. 哪些记录是交易安全事实，哪些只是可重建投影？

需要比较的候选策略：

| 候选 | 优点 | 风险/前提 |
| --- | --- | --- |
| 保留 FULL | 提交返回时有更强的本地持久化保证，最容易维持现有安全语义。 | 每次提交可能产生同步 I/O 抖动，必须测量热路径影响。 |
| 使用 NORMAL | 减少部分同步成本。 | 断电/系统崩溃时可能丢失已确认提交；若其后已向柜台发送，恢复合同必须能覆盖此窗口。 |
| 固定路径、跨 boot 可恢复 Journal | 可直接检查上次未结执行意图，增强本地恢复证据。 | 需要 boot 交接、版本迁移、清理、损坏恢复和多账户隔离合同。 |

**本 RFC 不批准降级同步级别。** 先建立崩溃注入实验和恢复证明，再决定是保留 FULL、调整批量/事务边界，还是改成固定路径恢复库。

---

## 4. 根因二：IPC 句柄没有单一生命周期所有者

### 4.1 根因说明

当前 Named Pipe 使用裸 ctypes 调用 Win32 OVERLAPPED I/O，并允许多个线程分别负责读、写、accept 和关闭。

这不只是“少了一把锁”。Win32 句柄的有效期、正在进行的 I/O、CancelIoEx 的取消语义、OVERLAPPED 完成通知和 CloseHandle 的时机共同构成一个资源生命周期。Python 的 _send_lock、_receive_lock 和 _close_lock 分别保护局部代码段，却没有一个对象对整个句柄生命周期拥有最终决定权。

### 4.2 目标：单一 IPC Reactor / Handle Owner

建议将所有 Named Pipe 句柄的创建、连接、读、写、取消和关闭收敛到一个专属 I/O Reactor：

- 每个进程只有一个 IPC I/O 所有者线程/事件循环。
- 只有该 Reactor 可以调用与句柄生命周期相关的 Win32 API。
- 其他线程通过有界消息队列提交发送、取消和关闭请求，不直接操作句柄。
- Reactor 管理每个连接的状态、OVERLAPPED 操作、完成通知和资源释放。
- 关闭过程按 OPEN → CLOSING → DRAINING → CLOSED 推进；取消请求发出后仍要处理完成通知，确认无在途操作后才关闭句柄。
- 句柄只关闭一次；连接所有权从 Listener 转交 Connection 时必须是原子状态转移。
- Listener 的关闭必须能够取消正在等待的 accept，不能依赖等待 accept 自己超时后才获得关闭权。

可选实现：

| 方案 | 评价 | 决策门槛 |
| --- | --- | --- |
| 在途 I/O 引用计数 + 单一 Handle 状态机 + `WaitForMultipleObjects` | 保留低连接数桌面场景下的简单线程模型，但彻底由单一状态机控制 `OPEN → CLOSING → DRAINING → CLOSED`，仅在 `inflight == 0` 后执行唯一一次 `CloseHandle`，并通过专用关闭事件即时打断等待。 | **推荐优先原型验证**：实现可控、极易通过 Windows 并发交错测试证明无竞态。 |
| Windows asyncio Proactor / IOCP | 与 Windows 原生异步 I/O 模型一致，避免为每个连接创建读写线程。 | 先做 Named Pipe API、取消、完成回调、连接关闭和目标 Python 版本的可行性原型。不能只凭 Proactor 支持 Socket 就推断 Named Pipe 生命周期完全适配。 |
| 专用 IOCP Reactor 线程 | 对句柄所有权和完成顺序控制更直接。 | 需要维护少量 Win32 完成端口封装，测试复杂度可控。 |
| 单线程同步 I/O | 实现简单。 | 只有在连接数、超时和阻塞上限可证明不会拖累关键控制服务时才考虑；不建议让 IPC 等待进入交易 Owner 线程。 |

**已确认选型（2026-12-06）**：采用**方案 A（在途 I/O 引用计数 + 单一 Handle 状态机 + `WaitForMultipleObjects`）**，保持单机低连接数场景下的简洁性与可验证性，不引入过重的 IOCP / Proactor 复杂性。

### 4.3 IPC 拓扑与消息边界

当前 Workbench、View Process、Owner 之间存在多段 IPC。后续应分别明确：

- 命令路径：谁负责身份校验、权限授权、幂等受理和回执关联。
- 只读视图路径：谁负责快照生成、版本标记和过期判断。
- 激活路径：只负责唤醒现有 Workbench，不得依赖 Runtime 交易锁。
- 关闭路径：谁有权发起取消，谁负责等待在途 I/O 排空。

可以评估减少不必要的 IPC 跳数，但不能为了“单跳”把只读 View 变成交易权持有者，也不能让 UI 直接写执行 Journal。先绘制现有协议和权限矩阵，再决定是否合并链路。

### 4.4 安全和背压

- 保留当前 Pipe 的本机限制、SID 校验、预期 PID 校验和消息 schema 校验。
- 队列必须有容量上限；行情/投影类消息可按语义合并，交易命令不能静默丢弃。
- 对超长消息、慢客户端、断线、重复请求和关闭期间到达的消息定义明确处理。
- I/O Reactor 不执行策略、不调用 SDK、不写交易 Journal。
- 连接断开不代表命令未执行；仍通过命令账本查询结果。

---

## 5. 根因三：Mutex 被混用为互斥、探测、退出等待和窗口激活

### 5.1 根因说明

以下四种需求应使用不同的操作系统原语：

| 需求 | 正确语义 |
| --- | --- |
| 防止重复 Owner | 排他互斥，只允许真正的 Owner 在生命周期内持有。 |
| 判断 Owner 是否存在 | 查询可信的进程实例注册信息，并验证进程身份。 |
| 等待 Owner 退出 | 等待进程内核句柄发出退出信号。 |
| 唤醒已运行的 Workbench | 通过独立激活消息/本地 IPC 请求已有窗口前置。 |

Mutex 适合第一项，不应兼任其余三项。

### 5.2 Runtime Owner 存活与退出协议

建议：

1. Runtime 启动时获取唯一的 Host Runtime Mutex；它只负责防止第二个 Owner 抢占。
2. Owner 成功获取 Mutex 后，注册 pid、进程创建时间、boot ID、实例 ID、IPC 地址和启动阶段。
3. 发现进程时读取注册记录，使用 OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION) 获取进程句柄，并校验创建时间，防止 PID 复用。
4. 等待退出时对已验证的进程句柄调用 WaitForSingleObject，不再以 150ms 周期尝试获取 Runtime Mutex。
5. Owner 正常退出时撤销注册；异常退出时由进程死亡和下一次注册修复陈旧记录。
6. 注册缺失、权限不足、PID 与创建时间不匹配等情况应返回“无法确认”，不能简单当作“Owner 不存在”。
7. 需要兼容启动早期尚未完成注册的窗口，可增加独立 READY/STARTING 握手，不得用短暂抢锁来探测。

注意：OpenMutexW 只能打开内核对象，并不能在所有情况下证明 Mutex 仍由 Owner 持有；不应将它作为完整的 Owner 存活判定方案。

当前 shutdown.py 已经具备 PID 创建时间检查和进程句柄等待能力。重构应复用这套能力，统一 runtime_owner_exists()、_wait_runtime_exit() 和实例注册的语义，而不是再造一套进程监控。

### 5.3 Clock Maintenance Gate 权限

当前 ClockActivity 对 Gate/Event 使用包含 AU 完全控制权限的安全描述符。建议：

- Gate 和 Owners Event 使用最小权限 ACL：当前运行用户 SID + SYSTEM；如维护服务使用独立服务 SID，则显式授予该 SID。
- 不向所有 Authenticated Users 开放完全控制。
- 明确谁可以创建、等待、释放 Gate，谁可以设置/重置 Owners Event。
- 增加多 Windows 用户/RDP 会话测试：低权限用户不能阻断合法 Owner 启动、伪造维护状态或清除其他 Owner 的活动标记。
- 既有 AccountLock 的 Owner Rights + SYSTEM ACL 保持独立审查，不因 Clock Gate 的问题而做无差别替换。

### 5.4 更新器锁与窗口激活分离

当前 launcher_lock() 作用域覆盖 launch_managed() 的大部分启动过程，包括更新检查/应用、拉起子进程及等待启动就绪。该锁的目标应是保护安装状态切换，而不是串行化用户每一次双击。

目标流程：

1. 新启动请求首先查询现有 Workbench/Runtime 实例。
2. 如果已有 Workbench 可用，发送独立的 ACTIVATE_WINDOW 请求并结束本次启动；不等待更新锁。
3. 没有可激活实例时，才进入更新启动流程。
4. 更新下载锁、版本切换锁和 Runtime 运行租约分开定义；下载不需要占用版本切换锁。
5. 版本切换锁只包裹制品校验、版本目录准备和 active.json 原子切换等必要临界区。
6. 启动目标进程后，在满足版本选择和进程创建的安全条件时释放启动锁；不能为了等待 UI READY 而长期持有全局 Launcher Mutex。
7. runtime_lease 继续保护运行中的版本目录，不能因为提前释放 Launcher Mutex 而允许更新覆盖正在使用的文件。
8. 如果启动失败，需要通过明确的启动结果/回滚协议处理，不通过长期持锁阻止其他启动请求。

更新器不能同时承担“防止版本切换冲突”和“阻止第二次启动”两种责任。已有窗口激活应优先于重复拉起。

---

## 6. 根因四：演进期兼容层造成多轨并存和权威分裂

### 6.1 单一权威不是“所有东西必须放在一个类或一个数据库”

需要按业务概念划分权威：

| 业务概念 | 唯一权威建议 | 其他模块允许持有的内容 |
| --- | --- | --- |
| 当前柜台持仓/委托/成交事实 | 柜台事实与经验证的账户快照 | 缓存、投影、差异解释，不可另算并覆盖柜台事实。 |
| 执行责任与发送意图 | 当前 boot 执行 Journal / 受控恢复合同 | 只读诊断和展示。 |
| 目标持仓、策略状态、配置 revision | DsvSession 领域状态 | Workbench 草稿、只读投影、提交中的命令 ID。 |
| 命令受理与回执 | 一个明确的命令账本/状态机 | 客户端缓存和只读状态副本。 |
| Runtime Owner 生命周期 | Runtime 实例注册 + Owner 持有的互斥锁 | 启动器的发现缓存。 |
| 凭证 | 统一 Credential Provider 抽象下的安全存储 | 配置中只存稳定引用和非敏感元数据。 |
| 安装版本 | active.json 与版本目录切换合同 | 更新 UI 状态和可回滚版本元数据。 |

单一权威是“同一个事实只能有一个可写裁决者”，不要求把只读缓存、历史库、执行 Journal 和账户目录强行合成一个数据库。

### 6.2 Legacy 与 Standalone 的路径收敛

- Standalone Runtime 是默认生产执行路径，保持单 Owner、单 SDK Sender、单执行账本写者。
- Legacy Kernel 只保留在明确标注的维护、兼容迁移或离线 QA 场景。
- Legacy 与 Standalone 不得在同一账户/同一运行会话内形成第二个发单控制者。
- 所有默认启动、发行包、更新器和工作台命令必须指向唯一生产路径。
- 先用调用图、入口矩阵和测试覆盖证明 Legacy 的剩余用途，再决定归档/删除；不能只因存在旧代码就进行大规模删除。
- if target_owner 一类适配分支只有在明确区分不同 Owner 合同且有独立测试时才保留；若生产路径只剩一种 Owner，应逐步移除无意义的动态分支。

### 6.3 凭证模型收敛

当前常规账户存储默认使用 Windows Credential Manager；便携模式则从便携目录的 private 配置读取凭证，并通过 _ConfiguredCredentials 提供读取接口。这是部署形态带来的两个存储后端，不能让它们演变成两套不同的安全合同。

目标：

1. 统一 CredentialProvider 接口：写入、读取、删除、凭证引用、能力声明和错误语义一致。
2. 账户目录、策略配置、导出文件和更新包中只保存凭证引用/非敏感账户元数据，不复制明文密码。
3. Windows 安装版继续使用当前用户的 Credential Manager。
4. **已确认决策（2026-12-06）**：**便携版明确采用明文凭证存储**（`private/OnlineTrader-defaults.json`），以满足便携目录直接拷贝迁移的使用方式；同时统一 `CredentialProvider` 接口，严禁凭证进入受管更新包（`ONLINE_TRADER_UPDATE_PAYLOAD/1`）、日志、异常文本、IPC 载荷或诊断报告。
5. 凭证迁移必须可验证、可回滚；不能在启动时无提示地覆盖现有凭证。
6. SimNow 的交易登录和 KQ 行情登录仍按提供方要求保留为两个逻辑凭证字段，但它们都通过同一凭证抽象安全存取。
7. 更新只读 Token、交易登录凭证和行情登录凭证应有不同的作用域、权限和轮换策略，不能混为一个 password 字段。

本 RFC 已确认便携版保留明文凭证文件存储，并聚焦于统一读写抽象与防泄漏边界。

### 6.4 配置与更新包的持久化边界

更新载荷禁止携带用户运行时配置、账户凭证和执行账本，是正确的边界方向。安装器仍需审查配置默认值迁移、失败回滚和旧版本恢复路径：

- 用户运行时配置、账户目录、凭证、历史缓存和执行证据均属于用户数据，不应被版本切换覆盖。
- 更新版本的默认参数模板与用户当前参数必须区分；默认模板升级不能等价于覆写用户配置。
- active.json 负责版本选择，不应成为用户配置迁移的旁路入口。
- 若确实需要配置 Schema 迁移，必须显式版本化、备份、原子提交和可恢复；更新回滚不能盲目覆盖迁移后的用户数据。
- 逐项审查 installer 中保留的 defaults restore/rollback 逻辑，确认其只恢复本次更新修改的受控文件，不会覆盖用户后来写入的配置。

### 6.5 临时数据与持久数据分类

统一定义每类数据的寿命、权威性和恢复方式：

| 数据 | 生命周期 | 是否跨 Boot 权威 | 恢复方式 |
| --- | --- | --- | --- |
| 当前 boot 执行 Journal | 当前 Owner/Boot | 否（符合 `AGENTS.md` §3.1，退出即删）；需明确崩溃残留处理 | 柜台事实核对 + 启动恢复合同；若需读取旧 Journal，必须另立版本化协议。 |
| 命令受理/回执 | **当前 Boot 生命周期**（覆盖客户端断连与 RPC 超时查询） | **否**（遵守 `AGENTS.md` §3.1 与 `workbench.md`：重启后不跨 Boot 自动续跑旧未决命令；跨 Boot 仅允许只读审计留痕） | 同次 Boot 内按 `command_id` 查回执；跨 Boot 由柜台事实与 Plan B 重建基线。 |
| 本机当日人工委托来源（`ManualOrderOrigins`） | 跨 Boot 保留（仅当日查询，清理 >31 天记录） | 是（仅作为当日人工来源证据，须关联柜台成交，不取代柜台持仓） | 按 `MachineGuid` 隔离的 LocalAppData SQLite 库读取并关联 `exchange_order_id`。 |
| 账户历史缓存 | 长期可重建缓存 | 否，柜台历史是源事实 | 按请求范围增量同步、可重试。 |
| 用户配置/账户目录 | 长期 | 是 | 原子更新、版本化迁移和备份。 |
| View/Workbench 投影 | 可随时重建 | 否 | 从 Owner/持久状态重新生成。 |
| 更新状态/下载缓存 | 版本生命周期 | 否 | 校验制品、必要时重新下载。 |

任何数据从“临时”改为“跨 Boot”，或从“可重建”改为“权威”，都必须有独立 RFC/迁移方案，不应由顺手调 SQLite 参数完成。

---

## 7. 目标架构草图

~~~text
                         ┌───────────────────────────┐
                         │       Workbench UI        │
                         │ 草稿 / 命令 ID / 状态查询 │
                         └─────────────┬─────────────┘
                                       │
                          命令 / 激活 / 只读查询分离
                                       │
                         ┌─────────────▼─────────────┐
                         │      IPC I/O Reactor      │
                         │ 唯一 Pipe Handle Owner    │
                         └──────┬──────────┬─────────┘
                                │          │
                      命令受理/状态       只读视图/激活
                                │          │
                  ┌─────────────▼───┐  ┌───▼────────────────┐
                  │ Command Ledger  │  │ View / Activation  │
                  │ 幂等/回执权威   │  │ 无交易写权限       │
                  └─────────────┬───┘  └────────────────────┘
                                │ 有界队列
                         ┌──────▼──────────────────────┐
                         │       Owner Scheduler      │
                         │ 固定优先级 / 单轮时间预算  │
                         └──────┬──────────────────────┘
                                │
                 ┌──────────────▼────────────────────┐
                 │ StandaloneDsvOwner / DsvSession   │
                 │ 唯一 SDK Sender / 领域状态权威    │
                 └──────┬───────────────────┬───────┘
                        │                   │
             ┌──────────▼────────┐  ┌───────▼────────────┐
             │ Execution Journal │  │ Broker Facts / SDK │
             │ commit-before-send│  │ 唯一账户外部事实源 │
             └───────────────────┘  └────────────────────┘

      Runtime Mutex：仅 Owner 防双开
      Process Handle：存活发现/退出等待
      Activation IPC：唤醒已有 Workbench
      Update Switch Lock：仅版本切换临界区
      Credential Provider：统一凭证引用和安全存储接口
~~~

说明：

- 这是逻辑边界图，不代表必须新增多个数据库或进程。
- IPC Reactor 与 Owner Scheduler 可以位于同一进程，但句柄操作和交易状态操作必须有清晰的线程/队列边界。
- Command Ledger 和 Execution Journal 是否同库，需要结合单写者、事务边界和故障恢复做决策。
- View 只能读取投影，不能成为第二个执行控制者。

---

## 8. 分阶段落地路线

不建议一次性重写 IPC、Owner、更新器和凭证系统。每一阶段都应保持可独立验收、可回滚。

### Phase 0：建立基线与不变量（先做，不改变运行行为）

- 画出 Workbench → View → Owner 的命令、状态、激活和退出调用图。
- 列出每个线程可以访问的 SDK 对象、SQLite 连接、Pipe Handle 和文件。
- 为 Owner round、SDK wait/poll、命令处理、Journal COMMIT、元数据查询和 IPC 请求增加耗时观测。
- 记录实际 P50/P95/P99、最大值、超时次数、队列长度和取消耗时。
- 明确临时 Journal 的崩溃恢复合同和便携版跨机器凭证需求。
- 对所有 Mutex/Named Event 建立名称、创建者、持有者、ACL、生命周期和用途清单。
- 建立命令状态与回执字段的唯一权威表。

**退出条件**：有完整调用图、资源所有权矩阵、当前延迟基线和待决策列表；没有通过猜测设定 100ms/5ms 硬阈值。

### Phase 1：先拆控制面与执行面（优先级最高）

- 定义命令状态机、稳定 command_id、payload hash 和状态查询协议。
- 将热新增合约改为受理后进入异步准备状态；元数据未就绪前不允许参与策略。
- 对历史同步、日历扩展、全量对账等慢任务使用同一任务受理模式。
- 让 Owner 每轮按固定数量/时间预算消费命令和低优先任务。
- 把配置 revision 收敛到唯一领域权威。
- 消除外层独立回执与领域回执的双重裁决；若暂时不能同事务提交，先实现明确的恢复协议。
- 将 RPC 超时改为“查询命令状态”的用户体验，不再把超时等同于失败。
- 保留 commit-before-send、UNKNOWN 占量和柜台核对合同。

**退出条件**：

- 注入 5 秒以上的新增合约元数据延迟，止损/保护性平仓和必要撤单仍能按既定调度推进。
- 命令入口不调用网络等待、SDK 长轮询或同步历史查询。
- 客户端超时后按 command_id 查询到准确的 ACCEPTED/APPLYING/COMMITTED/SUCCEEDED/FAILED/UNKNOWN 状态。
- 在领域提交前后、回执提交前后注入进程崩溃，重启后不重复发送，也不把未知副作用误报为失败。
- 配置 revision 不存在两套可独立递增的权威。

### Phase 2：收敛 Named Pipe 句柄所有权

- 完成目标 Python/Windows 版本下 Named Pipe IOCP/Proactor 可行性原型。
- 引入单一 IPC I/O Reactor，所有 Handle 生命周期操作在 Reactor 内完成。
- 把读、写、取消和关闭建模为连接状态机。
- 使用有界消息队列与明确背压策略。
- 逐步替换当前每连接 reader/writer 线程模式。
- 在迁移期间保留旧协议兼容，但禁止新旧传输层同时管理同一 Handle。

**退出条件**：

- Windows CI 覆盖 accept 与 close 并发、read/write 与 close 并发、取消完成通知、连接移交、认证失败、客户端提前断开和服务端连续启停。
- 每个 Handle 只关闭一次；没有未完成 OVERLAPPED 操作时才进入 CLOSED。
- 高并发连接与反复重连下 Handle 数量稳定，不随轮次增长。
- IPC 故障不会阻塞 Owner 风控调度。

### Phase 3：拆分系统互斥、退出等待和更新激活语义

- Runtime Mutex 只保留 Owner 启动防双开。
- Owner 进程注册记录加入/统一 PID、创建时间、boot ID、启动阶段和 IPC 地址。
- 退出等待统一使用已验证进程句柄；删除 Mutex 探测轮询。
- Clock Gate ACL 收紧到明确的用户/服务 SID + SYSTEM。
- Workbench 激活使用独立消息通道，重复启动优先激活已有窗口。
- 更新下载、版本切换、Runtime Lease 和启动激活分开管理。
- Launcher 锁只覆盖必要的版本切换临界区，不覆盖等待 UI READY 的长流程。

**退出条件**：

- 并发启动、启动中再次双击、Runtime 正常退出、Owner 崩溃、PID 复用和注册文件残留均有确定结果。
- 存活探测不创建、不获取 Runtime Mutex。
- 已有 Workbench 可在更新器锁竞争期间被唤醒。
- 多 Windows 用户/RDP 会话无法通过 Clock Gate ACL 阻断其他用户的合法 Runtime。

### Phase 4：收敛持久化、凭证和兼容路径

- 根据故障模型决定临时 Journal 是否保留 FULL、改为固定路径恢复或采用其他策略。
- 明确命令账本的跨 Boot 保留周期和未决命令清理规则。
- 统一 Credential Provider 接口，确定便携版的安全策略和迁移 UX。
- 审查更新载荷、默认参数模板和 installer rollback 的文件所有权。
- 清理不再需要的双重 revision、重复回执、无效 Owner 适配分支和重复启动路径。
- Legacy 保留范围以调用图、风险隔离和测试覆盖为依据，不做无差别删除。

**退出条件**：

- 每类数据有明确寿命、权威和恢复合同。
- 便携版没有未告知的明文凭证回退。
- 更新失败回滚不会覆盖用户后来修改的配置或凭证。
- 生产路径只存在一个发单 Owner 和一套可审计的命令/执行责任链。

---

## 9. 必须建立的测试与工程门禁

### 9.1 Owner 调度与命令

- 命令入口阻塞调用守卫：对网络、SDK 等待、历史查询和长循环做可注入阻塞测试。
- Owner round 分阶段耗时记录：SDK pump、事实核算、风险保护、账户收敛、普通开仓、辅助任务分开统计。
- 慢任务注入：5 秒、30 秒、断网、SDK 永不就绪、日历服务超时。
- 队列压力：满队列、重复命令、命令过期、取消、优先级抢占。
- 幂等/恢复：相同 ID 重试、payload 冲突、进程在每个事务边界崩溃、外部发送结果未知。
- 保护回归：在任何低优先级任务阻塞/失败期间，验证已有持仓保护与撤单责任不被跳过。

### 9.2 IPC

- Windows 专项并发测试，而不仅是 FakePipe 单测。
- accept/close、read/write/close、CancelIoEx/完成通知和连接移交的随机交错测试。
- 句柄计数、重复关闭和关闭后句柄值复用场景。
- 慢客户端、队列溢出、非法 SID/PID、协议版本不匹配和消息尺寸上限。
- 进程强杀与快速重启后，旧连接不会污染新连接。

### 9.3 Mutex、进程和更新器

- Runtime Mutex 竞争测试只验证防双开，不允许测试通过调用 Mutex 探测来判断存活。
- PID 复用模拟、注册文件缺失/损坏、进程访问被拒绝。
- WaitForSingleObject 正常退出、超时和进程强杀。
- 多用户 ACL 验证：非 Owner 用户无法获取/修改 Clock Gate。
- 更新锁持有时二次启动必须走窗口激活，不得等待更新锁超时后才失败。
- 在更新下载、版本切换、Popen、READY 和 Runtime Lease 各阶段注入失败，验证版本与用户数据一致。

### 9.4 Journal、凭证和迁移

- FULL/NORMAL/固定路径 Journal 的提交延迟基准和断电/进程崩溃注入。
- 验证柜台事实重建不会把上一 boot 的未知委托当作不存在。
- 凭证迁移、缺失、损坏、错误用户 SID、便携目录复制、跨机器导入和回滚测试。
- 更新包扫描禁止账户凭证、用户配置、运行账本和历史缓存。
- 所有凭证和 Token 在日志、异常、诊断报告和 IPC payload 中均不可泄漏。

### 9.5 指标建议

至少记录：

- owner_round_duration_ms、owner_phase_duration_ms
- owner_blocking_call_count、owner_blocking_call_duration_ms
- command_accept_latency_ms、command_queue_depth、command_age_ms
- command_status_transition_count、command_unknown_count
- journal_commit_duration_ms、journal_commit_failure_count
- ipc_inflight_operations、ipc_cancel_duration_ms、ipc_handle_count
- runtime_process_wait_duration_ms、launcher_lock_hold_ms

阈值应先从当前基线和实盘安全要求推导。对超过阈值的情况先告警、记录和复现；只有能够证明无正常 SDK 等待/系统抖动误报时，才将其升级为 CI 硬门禁。

---

## 10. 主要风险与待确认决策

| 决策 | 候选 | 评估重点 | 本 RFC 建议 |
| --- | --- | --- | --- |
| IPC 底层 | asyncio Proactor / 专用 IOCP Reactor | Named Pipe 支持、取消语义、线程所有权、目标 Python 版本 | 先原型，优先单一 Handle Owner，不先绑定框架。 |
| 命令持久化 | 与 DsvSession 同事务 / 独立 Command Store + 恢复协议 | 单写者、受理延迟、崩溃恢复、幂等性 | 先确定唯一命令权威和状态机，再决定物理存储。 |
| 新增合约元数据 | Owner 增量准备 / 独立只读连接 | SDK 线程安全、日历 API 阻塞性、行情连接复用 | 不允许当前 Owner 命令栈长时间等待；不未经验证跨线程共享 SDK。 |
| Owner 预算 | 固定毫秒阈值 / 按阶段预算 | SDK wait_update、磁盘同步、机器差异 | 分阶段测量，5ms 只作本地受理优化目标。 |
| Journal 同步 | FULL / NORMAL / 固定路径 | commit-before-send、掉电窗口、跨 Boot 恢复 | 暂保留 FULL，完成故障模型与测试后再决定。 |
| Owner 发现 | OpenMutex / Process Handle + Registry | 对象存在不等于持有、PID 复用、注册竞争 | 以进程句柄和创建时间为退出权威，Mutex 只防双开。 |
| 便携版凭证 | DPAPI / 主密码加密 / 显式明文兼容 | 可迁移性、安全性、用户体验、恢复 | 不允许静默明文降级；先确认便携版迁移需求。 |
| Legacy 路径 | 立即删除 / 隔离保留 / 逐步归档 | 维护入口、迁移依赖、QA 覆盖 | 先隔离生产路径，再按证据逐步归档。 |

---

## 11. 设计原则（后续实现 PR 必须遵守）

1. **交易主循环不等待控制面慢任务。**
2. **每个 Win32 Handle 只有一个生命周期所有者。**
3. **Mutex 只做排他，不做存活探测、退出通知或窗口激活。**
4. **客户端超时不等于服务端失败；命令必须可按 ID 查询。**
5. **本地事务原子性不等于柜台副作用 exactly-once；未知结果必须保守处理。**
6. **每个业务事实只有一个可写权威，投影和缓存不得反向裁决。**
7. **持久化级别必须匹配明确的故障恢复合同，不凭文件名或目录是否临时来决定。**
8. **便携版可以有不同部署方式，但不能有未声明的不同安全标准。**
9. **Legacy 可以暂时存在，但不能与 Standalone 共享生产发单权。**
10. **任何重构必须先证明优于当前方案，不能为了架构整洁引入更复杂的分布式系统。**

---

## 12. 本 RFC 的交付边界

本文件只定义目标架构、当前证据、待决策项、实施顺序和验收标准。

后续实现应拆分为独立 PR，至少包括：

- 控制面命令状态机与 Owner 有界调度；
- Named Pipe 单一 I/O 生命周期所有者；
- Runtime 进程发现/退出等待与更新器激活协议；
- Clock Gate ACL 收紧；
- Journal 持久化合同与凭证后端收敛；
- Legacy/Standalone 生产路径和更新配置边界清理。

**本 RFC 本身不修改代码、不调整数据库、不改变运行时行为，也不代表上述实现已经完成。**
