# PR-4：合并 ViewProcess，消灭第三常驻进程

## 1. 目标

删除独立常驻的 runtime-view-process，让 Workbench 直接使用 Owner 已经提供的只读发布和控制能力。

本 PR 依赖 PR-3：历史库已完成结构瘦身，历史同步与写入已迁移到 Workbench。这样 ViewProcess 删除时，只需要迁移清晰的读取边界，而不是搬运一套即将被删除的旧快照拼接逻辑。

## 2. 当前结构

当前 ViewProcess 由 runtime/standalone.py 启动，并由 ViewProcess._monitor() 监控重启。其职责包括：

1. 轮询 Owner 的 Workbench Snapshot 发布。
2. 通过 ViewHistory 维护 UI 视图历史/增量。
3. 轮询 Owner 的 AccountPublication，再向 Workbench 转发账户观察。
4. 为 Workbench 提供历史数据库分页读取。
5. 为 Workbench 提供 Runtime 日志分页读取。
6. 通过 WorkbenchEndpoint 校验命令白名单、查询 Journal 回执、配置预览。
7. 维护第二条/第三条 Named Pipe 和自己的生命周期。

ViewProcess 不拥有交易权，但它增加了一个常驻 Python 进程、监控线程、轮询线程和双跳 IPC。

## 3. 目标结构

目标常驻进程只剩 Workbench 和 Owner：

- Workbench：UI、视图订阅、历史 DB Worker、日志 Worker、导出 Worker、命令客户端。
- Owner：WorkbenchPublication、AccountPublication、ControlServer、DSV 策略和唯一 SDK 交易连接。

CTP 只读结算子进程属于短生命周期任务，不纳入常驻进程数量。

## 4. 职责迁移表

| 当前 ViewProcess 职责 | 新归属 | 具体要求 |
|---|---|---|
| Owner 视图轮询和转发 | Workbench | 直接读取 Owner 的 WorkbenchPublication |
| ViewHistory 增量/基线 | Workbench 或直接快照替代 | 保持版本、Boot、过期和重连语义；不强求保留无价值的中间历史 |
| 账户观察转发 | Workbench | 直接读取 Owner 的 AccountPublication |
| 历史 DB 分页 | Workbench 后台 Worker | 只读连接，PR-3 新 Schema |
| Runtime 日志分页 | Workbench 后台 Worker | 直接读取日志文件；限制读取范围和内存 |
| CSV/XLSX/JSON 导出 | Workbench 后台 Worker | 复用现有导出能力 |
| 命令白名单 | Owner ControlServer | Owner 端再次验证操作、账户、Boot、Scope、Revision |
| 回执查询 | Owner | 通过 Owner 自己持有的 Journal/内存状态查询，不再跨进程打开 Journal |
| 配置预览 | Owner | 根据当前配置和 Revision 在 Owner 内部验证 |
| ViewProcess supervisor | 删除 | 不再有第三个进程的监控/重启 |

## 5. 优先复用的 Owner 能力

### 5.1 WorkbenchPublication

Owner 已有 transport/workbench_snapshot.py：

- WorkbenchPublication 在 Owner 内发布完整 base/view。
- 使用 .snapshot 只读通道。
- 带 published_ns、published_utc、账户和 Boot 元数据。
- read_workbench_publication() 已负责检查 Schema、账户、快照新鲜度和版本一致性。
- RuntimeRequest 当前已有读取该 publication 的代码路径。

因此，优先让 Workbench 的订阅 Worker 直接使用该接口，而不是再建立一个 Owner→新代理→Workbench 的第三跳。

现有 ViewProcess 每 0.15 秒轮询 Owner，但 Owner publication 自身有发布间隔。删除中间轮询后，应以实际 UI 更新延迟为验收依据，不为保留 150ms 轮询而增加额外服务。

如果完整快照读取的带宽/CPU 成本明显高于现有增量协议，可在 Workbench 客户端实现有界本地差分；不得为此重新创建第三个常驻进程。

### 5.2 AccountPublication

Owner 已有 runtime/account_publication.py，并通过 .account-source 发布实时账户观察。

当前 ViewProcess 从该通道读取，再通过 .account 转发给 Workbench。目标是 Workbench 直接读取 .account-source，删除中间复制。

必须保留：
- 完整账户快照校验。
- 账户、Gateway Identity、Source Epoch、Boot ID 和 checkpoint 绑定。
- 快照最大年龄与 STALE/WAITING 语义。
- 有界分页和最大帧大小。
- 不等待 UI 读取；Owner 的 capture 不因客户端慢而阻塞。

### 5.3 ControlServer

命令必须由 Owner 做最终授权。客户端可做输入校验和 UI 体验优化，但不能成为安全边界。

Owner 端至少验证：

- 操作属于显式白名单。
- 账户与当前 Owner 账户一致。
- Boot ID 与当前 Boot 一致。
- Scope 与当前账户/合约/订单/持仓周期一致。
- 配置 Revision/目标 Revision 未过期。
- 命令 ID 的幂等和重复内容冲突。
- 同一命令的回执归属与状态。
- 用户权限和当前运行状态允许执行。

不要把 WorkbenchEndpoint 原样搬到 Workbench；也不要在 Owner 复制第二套命令白名单。应复用 standalone_commands.py、ControlServer 和现有 Kernel 命令入口。

## 6. 安全身份与 IPC

当前 Owner 的 trusted_control_pid / AccountPublication 可信客户端关系绑定 ViewProcess。移除它后必须重新绑定到 Workbench。

要求：

1. Owner 从可信启动上下文取得 Workbench PID，不接受客户端在普通命令 payload 中自行声明 PID。
2. 使用现有进程身份能力校验 PID、进程创建时间和父子关系，避免 PID 复用。
3. ControlServer 继续限制同一用户 SID 和可信进程。
4. AccountPublication 直接授权 Workbench，不得因删除代理而变成任意本机进程可读。
5. Workbench 仍校验 account_key、runtime instance、Boot ID 和快照版本。
6. Owner 的只读 Snapshot 通道也应明确其本机访问边界；若当前仅依赖 Named Pipe ACL，补充可信客户端验证。
7. 断连、Owner 替换、Boot 变化、快照过期必须继续显示为明确状态，不能显示旧账户快照为当前状态。

## 7. Journal 读者迁移

当前 runtime/operator_api.py 的 WorkbenchEndpoint 通过只读 SQLite 连接直接打开 Journal，查询 receipts、scope、checkpoint 和 events。

迁移后：

- 回执查询改为 Owner 内部 API。
- 配置预览改为 Owner 根据内存状态/当前 Journal 事务状态验证。
- Workbench 不再持有 Journal 文件路径，也不直接打开 Journal。
- 不把只读 SQL 查询接口暴露给 Workbench。
- 删除旧 ledger_scope、authority 等 Legacy/Replacement 账本兼容分支，不迁移到 ControlServer。
- 保留当前 Boot 的 Journal 内部事务和审计事件。

这是 PR-6 评估 Journal 内存化的前置条件之一。

## 8. 删除范围

确认直接客户端已完整覆盖后，删除：

- src/online_trader/runtime/view_process.py
- ViewProcess 在 runtime/standalone.py 的启动、监控和退出逻辑
- CLI 的 runtime-view-process 子命令及专用参数
- runtime/operator_api.py 中 WorkbenchEndpoint / RuntimeWorkbenchClient 双跳实现
- transport/runtime_view.py 中仅被 ViewProcess 使用的协议和代码
- desktop/runtime_client 中只为旧 ViewProcess 服务的客户端路径
- 不再使用的 ViewProcess supervisor 日志和诊断字段

删除前全仓搜索每个协议、类和 CLI 命令的消费者。若存在仍被其他独立工具使用的只读协议，应先迁移消费者，不能只按文件名删除。

同时更新：
- docs/architecture.md
- docs/storage.md
- docs/runtime.md
- docs/delivery.md
- 相关架构图、进程启动文档和静态门禁

## 9. Owner 零阻塞要求

Workbench 的慢操作必须在 Workbench 自己的后台线程执行：

- 历史 DB 查询/分页/导出。
- 日志文件读取/解析。
- 大表格构建前的数据处理。
- 历史 CTP 查询。
- 其他可选只读诊断。

Owner 只处理短小、有界的命令和快照发布。不得在 ControlServer 命令处理线程里同步读完整历史库或扫描大日志文件。

## 10. 验收

- 正常启动后不再出现 runtime-view-process 子进程。
- Workbench 能直接获得 Owner 快照和账户观察。
- 快照延迟、Boot 切换、Owner 崩溃、重连行为不退化。
- 命令白名单、Scope、Boot、Revision、幂等回执仍由 Owner 验证。
- Journal 不再有 Workbench/ViewProcess 外部读者。
- 历史 DB 查询、日志读取和导出期间，Owner tick、行情处理和订单发送不被阻塞。
- Workbench 崩溃/退出不影响 Owner 的交易执行和保护。
- Owner 崩溃时 Workbench 能检测到并按现有恢复合同重新附着。
- 本机未授权进程不能读取账户敏感数据或发送命令。
