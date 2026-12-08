# OnlineTrader 开发规范

OnlineTrader 是独立 Windows 产品。G0 原始规格索引见 [spec-source.json](docs/spec-source.json)。
开发时必须保留既有工作成果；严禁直接导入 V7、vnpy、DSV 原版程序及其凭据、数据库或运行环境。

---

## 1. 唯一生产运行路径

OnlineTrader 生产运行、启动、重启、验收与打包统一采用 **Standalone Trading Runtime**（旧 Legacy Kernel 与 Replacement 双轨生产路径已退役，仅通过 Git Tag 保存历史）：
- 普通用户入口：`online-trader-desktop --runtime-root <目录>`，或配置便携版直接双击 `OnlineTrader.exe`。
- 统一入口先附着已有 Runtime，缺失时以 `NOT_STARTED`（`DISARMED`）启动 Owner，再打开同一个 `WorkbenchWindow` / `WorkbenchLayout`。
- `runtime run` 和 `--runtime-pipe` 仅保留为运维及高级附着入口；CLI 不提供交易命令或无人值守调度，禁止另建第二套界面。
- **Isolated QA**（`qa/dsv_parity/`、`qa/test_runner.py`、`qa/target_owner/offline_runtime.py`）仅用于离线回放与策略差分对照，严禁接入生产在线模式（各边界见 [architecture.md](docs/architecture.md)）。

---

## 2. 按任务定位文档与源码

| 任务类型 | 必读文档 | 说明 |
| --- | --- | --- |
| 项目交接与全局上手 | [HANDOVER.md](docs/HANDOVER.md) | 启动入口、任务导航、未决事项与版本核实 |
| 架构与模块定位 | [architecture.md](docs/architecture.md) | 确认执行路径、模块入口与禁止越权边界 |
| 执行、订单、持仓收敛、权限、时钟 | [runtime.md](docs/runtime.md) | 单 Owner/Sender、临时 Journal、收敛与市场门禁 |
| 委托/成交/持仓归属、份额记账、"目标"术语 | [ownership.md](docs/ownership.md) | 二元归属、人工份额回放、重启跨日归属、状态词汇对照 |
| DSV 策略规则与参数 | [strategy.md](docs/strategy.md) | B01–B20 基准、慢部分成交差异、纯逻辑边界 |
| Qt 界面与工作台交互 | [workbench.md](docs/workbench.md) | CommandBus、过期快照放行、柜台核对提示、托盘退出 |
| 配置、缓存与持久化 | [storage.md](docs/storage.md) | 柜台权威、临时执行库、可重建历史缓存、对账单边界 |
| 测试与验收 | [testing.md](docs/testing.md) | 编译命令、离线 Profile、独立验收记录要求 |
| 打包与更新 | [delivery.md](docs/delivery.md) | 随包配置清单、白银规则、更新载荷与交付核对 |
| 诊断与排障 | [diagnostics.md](docs/diagnostics.md) | 诊断旁路、事件模型与脱敏边界 |

> [!IMPORTANT]
> 若发现文档合同与当前源码冲突，立即报告 `CONFLICT / NEEDS_REVIEW`，不得静默采用旧结论或通过改文档掩盖源码缺陷。
> `.agents/skills/` 中的 Skill 仅定义任务工作流而非独立业务合同；`AGENTS.md` 与上述权威文档优先于冲突的 Skill 条目，若发现 Skill 与现行合同冲突，应按 `CONFLICT / NEEDS_REVIEW` 报告而非照搬过期指引。

---

## 设计与减法审查

架构设计、跨模块改动或存量减法审查采用 [occam-review](.agents/skills/occam-review/SKILL.md)。先核实用户入口、权威数据源和已有机制，再说明新增状态或抽象解决的问题。删除前追查调用方、引入原因及受影响的保障。证据不足列为 D 类待查。普通局部修复按影响范围处理。涉及交易决策时，结合 [trading-change-review](.agents/skills/trading-change-review/SKILL.md) 核对正确性。

## 3. 交易业务与安全红线

1. **单 Owner / 单 Sender / 单 SQLite 写者**：同一台 Windows 主机最多一个 Runtime；不同主机不互斥（允许同账户多机按柜台规则运行）。每次启动创建进程所有的临时执行库，退出即删除，不跨 boot 交接。严禁把交易 SDK/下单/撤单/保护逻辑移出当前 Owner。**限定例外（已批准）**：允许两类完全隔离的**只读 CTP 子进程**以隔离原生 DLL 崩溃与阻塞释放——（a）仅含 CTP `MdApi` 的只读行情接收器（`--ctp-md-worker`，`gateway/ctp_worker.py`，严禁创建 `TraderApi`）；（b）仅用于 SimNow 历史结算单只读查询的短生命周期子进程（`--ctp-settlement-worker`，`gateway/ctp_settlement.py`，仅调用 `ReqAuthenticate`/`ReqUserLogin`/`ReqQrySettlementInfo`）。两类子进程均严禁下单/撤单、严禁访问交易控制管道或临时执行库、无任何账户交易事实写权限。
2. **期货账户权威与 `NOT_STARTED` / `DISARMED` 铁律**：柜台为持仓、委托、成交、资金的最终权威。`NOT_STARTED`（含冷启动及跨交易日换日后、用户尚未点击启动策略前）只同步事实、推算目标并预览，**严禁执行任何自动开仓、自动平仓或自动撤单**。
3. **`commit-before-send` 与 `UNKNOWN` 占量**：每次发单/撤单前必须先写入临时 Journal；调用结果未知（`SEND_POSSIBLE` / `UNKNOWN` / `CALL_RETURNED`）时保留最大剩余占量防重，Standalone 采用 8 秒短超时经 `local_ttl_expiry` 自动释放（不伪造 `DEFINITELY_NOT_SENT`，含 60 秒开仓防重冷却与 8 秒人工仓保护等待）并在迟到原生回报到达时允许重绑。所有退出路径共享同一剩余目标；撤单请求未终态前不释放占量，GUI/策略生命周期不得删除保护。
4. **控制通道隔离**：交易控制仅通过同一 Windows 交互用户的 Workbench 通道提交；CLI、公开 API、委托工具仅只读。旧 `runtime-control.json`、`private/operators.json`、watchdog 与 handoff 文件一律忽略。
5. **参数计算与模板预览边界**：33 项模板、批量 CSV 导入导出、偏移计算器（`offset_calc`）仅返回预览结果，不得直接写入交易权限或覆盖生效配置/保护计划；计算与生效绑定数据哈希与预览哈希，不得以今日未完结 K 线作回退。
6. **外部对账单只读边界**：对账单比较只读；仅在 `ONLINE_SIM`/开发账本且 Owner 关闭、周期全部平仓、委托终态一致时允许原子登记费用与回执，不改写成交价量或保护，且保持 `DISARMED`。
7. **QA 与可选算法边界**：QA 注入端口严禁接入在线生产模式。可选算法执行模块（`optional/algo_execution/`）必须保持零核心静态导入、默认关闭与 fail-closed，且仅允许作用于普通开仓（`ORDINARY_OPEN`），严禁接管平仓、止损、保护、强平或收敛。
8. **面向用户的故障自助恢复底线**：界面向用户展示的**可处置故障**（如过期合约、配置损坏、保存冲突、可重建缓存损坏、后台启动或连接异常等）不得沦为死胡同——不得要求普通用户手动修改 JSON/INI/SQLite、运行命令行或强制结束进程才能恢复，须提供清晰原因说明与真实有效的界面处置入口（外部不可控异常须提供安全等待与恢复指引，正常策略/风控拦截仅作规则说明）；任何恢复操作均不得突破上述交易安全红线（严禁擅自清除 `UNKNOWN` 占量、破坏 `DISARMED` 零自动发单或带持仓强杀 Owner）。
9. **交易持续可用原则（核心交易非阻塞）**：只要**账号数据正常、行情正常、策略正常**，就必须保持能够正常进行交易。无论出现什么核对或判断类问题（如无法核对持仓、无法判断委托等），都不能阻塞交易进行。
10. **委托/订单/持仓二元归属原则**：所有委托、订单与持仓在分类与处理上**只分为两类**——**本机记录的人工操作**与**非人工操作（无论是否由本机策略进行）**。在进行持仓收敛、平仓、撤单、保护、预算核算等业务处理时，只按照这两类做区分与处理，不得再细分额外归属类别或因此引入阻塞分支。
11. **策略职责与目标持仓语义**：策略只负责判断合适的买卖点位与手数；目标持仓是意图而非必须 100% 达成的硬约束，期货市场未必能成交，未成/部分成交属正常结果，不得因此阻塞交易或强追。
12. **开仓宽松、平仓严格**：开仓侧能成交就成交、买不到就算了，不引入阻塞或强追分支；平仓侧（止损、止盈、保护、强平、收敛）到达目标点位必须及时执行直至完成。`NOT_STARTED` 零自动交易不拦截用户显式发起的人工操作。

> [!IMPORTANT]
> **Standalone 落地边界**：Standalone Trading Runtime 为唯一生产执行路径，已按第 9、10 条及全局减法原则完成简化：采用 `NOT_STARTED / TRADING / USER_STOPPED / MAINTENANCE` 最小权限模型（冷启动与跨日换日一律重置为 `NOT_STARTED`、零自动开平撤）、单一 `_plan_side_close()` 统一收敛与人工平仓循环、4 层极简订单模型（已移除后台 Probe 状态机、第二套只读探测连接、跨日人工结案、`MAX_CANCEL_TOTAL_ATTEMPTS` 永久停撤、独立 `cross_day_cleanup` 状态机、`STARTUP_EVIDENCE_PENDING` 阻塞与 `EXTERNAL_ORDER_PRICE_CONFLICT` 阻断）、`ManualOrderOrigins` 单日单次加载+尽力写入非阻塞 SQLite，以及极简物理防线（`NOT_STARTED` 零自动交易、连接/重连实时快照等待、交易所时段与开仓 `QUOTE_AGE`、8 秒短超时防重与迟到重绑、SHFE/INE 分桶不一致保护、交易所拒单退避及 `E_STORAGE` 停机）。

---

## 4. 用户授权范围

默认选择 Standalone 路径**不授予**以下操作权限，以下动作均须本次会话用户的明确授权：
- 连接模拟或实盘期货账户；
- 执行真实或模拟报撤单；
- 新增、调整或运行测试套件；
- 安装系统服务、执行打包构建、发布 Release 或切换生产版本。

---

## 5. 测试与交付约束

### 5.1 测试执行规范
- **日常源码改动后默认只运行编译检查**（必要时可运行只读静态门禁 `.\.venv\Scripts\python.exe -X utf8 scripts\static_gate.py`，不连柜台、不运行测试、不自动改码）：
  ```powershell
  .\.venv\Scripts\python.exe -X utf8 -m compileall -q src tests qa
  ```
- 未经明确要求测试或打包，**不得擅自新增、修改或运行测试**。
- **每次获准打包前**，必须先向用户确认是否运行该包对应的全量测试：
  - 若用户批准全量测试：构建前独立运行全局产品测试（`.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -v`，`PYTHONPATH=src`），构建后对最终制品做独立验收；
  - 若用户明确拒绝测试：可跳过构建前测试与构建后功能验收，但必须在交付说明中**明确标明未测试**、列出省略项，不得宣称测试或验收通过；非测试类的制品完整性、配置内容核对与 SHA-256 校验仍须执行。
- 每次打包/测试选择仅对当次有效，不得沿用过往授权。验收声明必须写明完整候选 SHA、场景/fixture、运行环境及 `PASS / FAIL / SKIP / NOT_RUN` 计数。

### 5.2 随包配置与完整制品交付
- **本机私有账号与令牌优先从 `.local/` 查找**：极狐发布令牌、自动更新只读令牌、模拟期货账号等本地私有凭据统一放在仓库根目录被 `.gitignore` 忽略的 `.local/` 下（如 `.local/jihulab-release.json`、`.local/jihulab-release.token`、`.local/jihulab-read.token`、`.local/jihulab-owner.token`、`.local/sim-futures-accounts.txt`）；需要相关凭据时优先从 `.local/` 读取，严禁提交到 Git、严禁打印明文、严禁将 `.local/` 整体打入制品。
- **完整交付制品必须随包带齐配置**（首次/全量安装器、便携包 `RuntimeConfigured`、客户包、测试包均适用）。禁止交付缺配置、空配置或占位配置包；含账户口令的制品只通过获准私有渠道交付。
- **受管程序更新载荷（`ONLINE_TRADER_UPDATE_PAYLOAD/1`）例外**：仅含程序本体与 `update-payload.json`（`standalone: false, requires_managed_root: true`），严禁包含 `runtime/`、`OnlineTrader-defaults.json`、`OnlineTrader-parameters.json`、`OnlineTrader-overrides.json`、`algo-execution.json`、`market-data.json`、`update-source.json`、`active.json`、`OnlineTrader.ini`，以免覆盖用户既有配置；单独解压直接启动须 fail-closed 拒绝运行（详见 [delivery.md](docs/delivery.md)）。
- **可选算法默认不随包打包**：`build-portable.ps1`、`build-test-portable.ps1`、`build-update-payload.ps1` 与 `freeze-portable.ps1` 默认排除 `optional/algo_execution/`，仅在显式传入 `-IncludeAlgoExecution` 时打入。
- 独立 Trading Runtime 新交付必须显式带入 `runtime.json` 及已确认的 `OnlineTrader-defaults.json`、`OnlineTrader-parameters.json`（不得依赖已废弃的 `runtime-control.json` / `private/operators.json`）。
- **白银合约规则**：正式交付物允许随包配置白银（含白银主连及上期所 `ag` 具体合约月），适用与其它品种相同的配置校验要求；不得仅因存在白银配置而停止交付，也不得未经确认擅自增删或替换白银合约。
- **交付前检查最终制品本身**：对 ZIP 检查归档内容，对安装器在隔离目录安装验证，使用用户实际启动入口验证配置可读取，记录版本、制品 SHA-256 与配置核对结果（省略口令等秘密）。任一检查失败则停止交付。

---

## 6. 编码、异常与并发规范

四层优先级：`L4 交易业务与安全合同 > L3 架构与异常/并发约束 > L2 Ruff 静态检查 > L1 代码格式`。低层规则不得凌驾于高层业务合同之上。

1. **格式与变更边界**：新建 Python 文件须符合 [pyproject.toml](pyproject.toml) 中的 Ruff 格式规范（120 列、4 空格、单引号）；存量历史文件仅保证本次新增/修改代码遵循规范，**格式化、重构与业务修复不得混杂**（核心交易文件必须独立提交），不得擅自扩大修改范围或自动批量修复无关历史代码。
2. **接口合同与命名**：新增跨模块公共接口（行情、SDK 适配、订单执行、Runtime 命令、策略决策、可选算法、GUI/Runtime 数据交换）须带明确的参数与返回值类型注解；交易关键参数优先使用关键字参数；时间、价格、数量、偏移量变量名须体现单位。
3. **语义明确与复用**：优先复用现有领域模型、错误码与业务判断函数；**禁止混淆 `None`、`0`、`False`、`NaN` 与 `UNKNOWN` 交易状态**（严禁 `quote.get('price') or 0` 类模糊回退）；禁止为满足格式、复杂度或类型检查而改变既有业务行为。
4. **异常处理**：禁止无依据地吞掉影响交易正确性的异常（核心链静默 `except` 受 [scripts/static_gate.py](scripts/static_gate.py) 约束）；超时、断线和 SDK 异常按第 3.3 节处理，不得直接视为报撤单失败。
5. **并发与线程所有权**：
   - GUI 线程禁止无界等待、阻塞网络 I/O 或长耗时查询；Qt 控件仅在所属 GUI 线程中操作。
   - Runtime 热路径不得同步等待非关键日志、历史缓存或诊断上传；禁止持有业务锁执行网络 I/O 或等待外部回报。
   - 锁、线程、队列与定时器须有明确所有者与退出机制，交易命令与可丢弃诊断数据不得共用丢弃策略；**禁止通过固定 `sleep()` 掩盖竞态或状态同步问题**。

---

## 7. 文档更新要求

仅当代码修改**改变了其他开发者需要遵守的架构合同、业务规则，或改变了用户需要了解的使用/测试/交付方式**时，才同步更新对应的 `docs/*.md` 文档。普通的 Bug 修复、内部辅助函数重构、性能优化、单测补充不要求修改正式文档。
