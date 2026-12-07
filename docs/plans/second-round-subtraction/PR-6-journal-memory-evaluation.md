# PR-6：Journal 内存化评估（可选）

## 1. 目标

在 PR-4 删除 ViewProcess/WorkbenchEndpoint 对 Journal 的跨进程直接读取后，重新评估当前 Boot Journal 是否仍需要临时文件 SQLite。

PR-6 是评估工作包，不预设最终必须改为 :memory:。如果临时文件 + WAL + NORMAL 已经足够简单且性能可接受，则保留现状，不做无收益的改造。

## 2. 前置条件

必须先完成：

- PR-2：FULL 已降为 NORMAL，事务合同已验证。
- PR-4：Workbench 不再直接打开 Journal 文件。
- 全仓审计：没有任何其他进程、工具或诊断流程读取 Journal 文件。
- 已确认所有跨 Boot 恢复只使用柜台事实、配置持久化和 startup inference，不读取旧 Journal。
- 已确认运行时不需要向用户导出 Journal 文件。

未满足以上条件时，不允许改成内存数据库。

## 3. 读者与写者审计

全仓搜索并逐项核对：

- sqlite3.connect(session.ledger)
- sqlite3.connect(ledger_path)
- Journal 路径的只读 URI。
- 直接读取 scope、checkpoint、receipts、events、effects、native_orders、native_trades 的模块。
- 测试工具、诊断导出和 CLI 是否假设 Journal 是文件。
- RuntimeSessionStorage.ledger 的所有消费者。
- 是否有外部脚本通过临时目录读取当前 Journal。

只有确认没有跨进程读者后，才能考虑移除 WAL。

## 4. 候选目标

如果决定内存化：

- Journal 在 Owner 进程内创建 :memory: SQLite。
- 保留单写者、事务、Schema 校验和 prepare(effect)。
- 保留 commit-before-send 顺序。
- 所有查询由 Owner 内部方法完成。
- 不暴露数据库连接或 SQL 到 Workbench。
- 不将 Journal 数据复制到另一份内存状态库。
- 删除临时文件目录中仅为 Journal 服务的部分；但不得删除仍被日志、诊断或其他运行产物使用的目录。

内存化后不再使用 WAL，需重新判断：

- wal_runtime_supported()
- validate_sqlite_runtime()
- PRAGMA journal_mode=WAL
- PRAGMA synchronous=NORMAL
- wal_autocheckpoint

如果 SQLite 不再使用 WAL，则 WAL-reset 版本门禁才可能删除。不能仅因为 synchronous 从 FULL 降到 NORMAL 就删除版本门禁。

## 5. 交易语义说明

内存 SQLite 仍然可以提供当前进程内事务原子性，但不提供进程崩溃后的持久性。

因此 commit-before-send 在内存模式下表达的是：

1. 当前 Owner 内部先完成原子状态变更。
2. 事务成功后才调用 SDK。
3. 事务失败绝不发送。
4. Owner 崩溃后不从旧 Journal 恢复；下一 Boot 必须先重新同步柜台事实。

它不再表达“外部存储已经 fsync，断电后一定能读回”。文档、诊断和测试不得夸大内存 Journal 的持久性。

## 6. 决策门槛

实施内存化必须同时满足：

- 全量读者审计为零外部消费者。
- 进程重启恢复不依赖 Journal。
- 性能基准显示内存化有可测量收益，或显著降低文件/WAL 生命周期复杂度。
- Owner 崩溃、SDK 发送结果未知、断电恢复等场景有明确柜台对账路径。
- 测试覆盖所有事务和订单发送边界。

如果性能提升不明显，或引入额外状态同步/调试困难，结论应为“不改，继续使用临时文件 SQLite + WAL + NORMAL”。

## 7. 验收

- 当前 Boot 的事务原子性和 prepare-before-send 完全不变。
- Workbench/其他进程无法访问 Journal。
- Owner 重启后不尝试恢复上一个 Boot 的 Journal。
- 柜台委托、成交、持仓事实仍能完成重启后的核对。
- SQLite 内存模式不引入第二套账本或状态副本。
- 性能对比记录真实 P50/P95/P99，而非仅凭主观判断。
