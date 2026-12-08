# OnlineTrader 历史真实案例验证集

以下 7 个案例均来自 OnlineTrader 的真实架构演进与减法实践（涵盖第二轮架构减法 PR-1 至 PR-5 及 Standalone Runtime 收敛），用于校验 `occam-review` 能否准确区分：**真实业务需求**、**过度设计**、**可删除/简化逻辑**与**必须保留的安全保障**。

---

## 案例 1：人工与非人工持仓区分

- **参考路径 / 历史提交**：`src/online_trader/dsv_storage/manual_origins.py`、`src/online_trader/dsv_runtime/manual_inventory.py`（提交 `d3735a6`、`9463cc9`、`32b03d8`）
- **真实业务需求**：仅区分“本机明确记录的人工开仓”与“非人工操作”，使策略收敛不误平本机人工开仓，且无法确认来源时按非人工处理。
- **过度设计（无效/可简化复杂度）**：维护多维归属分类器（本机策略/他机策略/外部客户端/历史残留/未知）、跨多日历史来源模糊匹配，或在主热路径同步阻塞写入 SQLite 并因来源库异常阻断核心交易。
- **可以删除/简化的逻辑**：移除模糊匹配与跨日来源表，简化为“精确原生委托 ID + 当前交易日”单次加载与异步/尽力持久化；来源缺失时直接归为非人工。
- **必须保留的安全保障**：`AGENTS.md` §3 #10 二元归属与本机人工仓 8 秒防误平保护窗口、SQLite `WAL + NORMAL` 配置、损坏数据库文件自恢复（备份坏库并重建，不崩溃、不阻塞交易）以及真实的降级诊断提示。

---

## 案例 2：跨交易日持仓处理

- **参考路径 / 历史提交**：Standalone Runtime 换日逻辑与单一 `_plan_side_close()` 收敛循环（见 `docs/runtime.md`）
- **真实业务需求**：日内策略不持仓过夜；跨交易日换日后必须安全回到 `NOT_STARTED`，零自动开平撤，待用户手动启动后再基于柜台真实持仓收敛。
- **过度设计（无效/可简化复杂度）**：引入独立的 `cross_day_cleanup` 状态机、跨日人工结案弹窗流程、多套跨日持仓归属映射与历史持仓状态回放。
- **可以删除/简化的逻辑**：删除独立 `cross_day_cleanup` 状态机与跨日人工结案分支，统一由换日重置 `NOT_STARTED` + 柜台实时持仓 + 单一 `_plan_side_close()` 处理。
- **必须保留的安全保障**：换日后强制重置为 `NOT_STARTED`（严禁任何自动开仓、自动平仓或自动撤单）；SHFE/INE 分桶不一致保护（`position_buckets_inconsistent` 为 True 时禁止猜测 `CLOSETODAY` vs `CLOSE`）。

---

## 案例 3：历史成交和委托同步

- **参考路径 / 历史提交**：PR-3 提交 `53f1c18`、`c228853`、`a164816`、`25584f9`
- **真实业务需求**：报表与对账需要查询官方结算单/历史成交，但不应拖慢或干扰实时交易 Owner 热路径。
- **过度设计（无效/可简化复杂度）**：在交易 Owner 进程内常驻历史快照采集器与后台同步线程，把日内实时快照与官方历史结算混在同一张表/同一套同步状态机里。
- **可以删除/简化的逻辑**：将官方结算历史 v2 与日内快照解耦，从 Owner 移除历史快照采集与同步 worker，下沉至 Workbench UI 按需/显式同步。
- **必须保留的安全保障**：只读结算单子进程隔离（`--ctp-settlement-worker`，严禁下单/撤单/写执行库）、SQLite 5s `busy_timeout`、非阻塞历史 worker 关闭，以及历史缓存损坏可重建、不阻塞核心交易。

---

## 案例 4：View 与 Runtime 的职责边界

- **参考路径 / 历史提交**：PR-4 提交 `8dab894`、`4aff619`、`0ce0787`、`e1d4ecd`、`f728980`
- **真实业务需求**：Workbench UI 需要展示实时状态、回执、参数预览并提交受控交易命令，同时保持单 Owner / 单 Sender 权限边界。
- **过度设计（无效/可简化复杂度）**：在 Owner 与 Workbench 之间额外架设独立的 `ViewProcess`、`WorkbenchEndpoint` 中间进程与多跳转发协议，重复维护一份运行态投影。
- **可以删除/简化的逻辑**：移除 `ViewProcess`、`WorkbenchEndpoint` 及 `runtime-view-process` CLI，由 Workbench 直接订阅 Owner 发布流并在本地只读历史与日志。
- **必须保留的安全保障**：单 Owner 控制通道隔离（同用户 Named Pipe + PID 与创建时间校验的 `TrustedClientGuard`）、回执白名单、fail-closed 守卫、停机排空与断线重附着能力；GUI 线程禁止阻塞网络 I/O。

---

## 案例 5：数据库和 Journal 的重复状态

- **参考路径 / 历史提交**：PR-2 提交 `81e6b19`、`8e7c169`
- **真实业务需求**：在单次启动生命周期内实现 `commit-before-send` 与发单占量追踪，防止进程内重发。
- **过度设计（无效/可简化复杂度）**：把每次启动新建、退出即删的临时 `Journal` 当作跨 boot 长期账本维护，保留永远不可达的 v1 Schema 迁移路径，或在临时库上强加过重的同步落盘策略。
- **可以删除/简化的逻辑**：删除不可达的 v1 Journal 迁移代码；在 WAL 模式下将临时 Journal 调整为 `synchronous=NORMAL`；明确柜台是跨重启后的唯一持仓/委托权威。
- **必须保留的安全保障**：单 SQLite 写者、每次发单/撤单前严格 `commit-before-send`、8 秒短 TTL 占量防重与迟到原生回报重绑、遇到真实 `E_STORAGE` 存储故障时的安全停机防线。

---

## 案例 6：多套凭证或状态模型

- **参考路径 / 历史提交**：Standalone Runtime 收敛（退役 Legacy Kernel / Replacement 双轨生产路径及旧控制文件）
- **真实业务需求**：生产环境需要清晰、可预测的交易授权状态与单一配置/凭证入口。
- **过度设计（无效/可简化复杂度）**：同时保留多套生产运行路径、多套权限/订单状态枚举，以及兼容已废弃的 `runtime-control.json`、`private/operators.json`、watchdog/handoff 文件。
- **可以删除/简化的逻辑**：统一至唯一生产路径 Standalone Trading Runtime，收敛为最小 3+1 授权模型（`NOT_STARTED / TRADING / USER_STOPPED / MAINTENANCE`）与 4 层极简订单模型，直接忽略已废弃的旧控制文件。
- **必须保留的安全保障**：`NOT_STARTED` 零自动发单/平仓/撤单铁律；`USER_STOPPED` 停止开仓与收敛但保留在途保护性平仓；`MAINTENANCE` 安全排空；配置与凭证边界不泄露明文。

---

## 案例 7：不必要的异常恢复流程

- **参考路径 / 历史提交**：PR-1 提交 `fab9ef7` 及 Standalone Runtime 物理防线简化（见 `docs/runtime.md`）
- **真实业务需求**：当连接波动、撤单迟迟未终态或启动阶段证据尚未齐备时，系统应安全等待或按固定规则恢复，既不误下单也不永久卡死。
- **过度设计（无效/可简化复杂度）**：为低概率理论异常建立后台 Probe 状态机、第二套只读探测连接、`MAX_CANCEL_TOTAL_ATTEMPTS` 永久停撤锁死、`STARTUP_EVIDENCE_PENDING` 全局阻塞、`EXTERNAL_ORDER_PRICE_CONFLICT` 死锁，以及不再调用的启动期推断辅助函数。
- **可以删除/简化的逻辑**：移除后台 Probe 状态机、第二套探测连接、永久停撤上限、阻塞式启动/价格冲突死锁及死代码辅助函数（`fab9ef7`）；改用定期恢复探测、单轮非策略单撤单排序与 8 秒短 TTL 自动释放。
- **必须保留的安全保障**：连接/重连后的实时快照等待、交易所时段与开仓 `QUOTE_AGE` 门禁（只拦开仓、永不拦保护性平仓与撤单）、60 秒开仓防重冷却、8 秒短 TTL 占量与迟到回报重绑、交易所拒单退避。
