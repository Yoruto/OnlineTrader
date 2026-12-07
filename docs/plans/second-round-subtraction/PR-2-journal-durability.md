# PR-2：Journal 持久化降级

## 1. 目标

Standalone 的 Journal 每次启动都由 RuntimeSessionStorage 创建新的临时目录，退出时清理；进程崩溃后下一次启动也不会复用上一次 Boot 的临时目录。跨 Boot 事实恢复走实时柜台快照和 startup_inference.py，不读取旧 Journal。

因此，需要重新评估 Journal 每次事务使用 synchronous=FULL 的收益，但不能把“没有跨 Boot 恢复”误解为“可以删除事务”或“可以先发单再记账”。

## 2. 当前源码事实

- runtime/session_storage.py 使用随机临时目录和随机 Boot ID。
- dsv_storage/journal.py 在连接后设置 WAL、synchronous=FULL 和 WAL 自动 checkpoint。
- Journal.transaction() 仍负责原子提交。
- prepare(effect) 必须在 SDK 发送前提交。
- runtime/operator_api.py 的 WorkbenchEndpoint 当前会以只读方式打开同一 Boot 的 Journal，查询 receipts、scope、checkpoint 和 events。
- 因为存在并发只读连接，PR-2 不应同时切换为内存数据库或删除 WAL。

## 3. 修改决策

### 3.1 本 PR 修改

将：

PRAGMA synchronous=FULL

改为：

PRAGMA synchronous=NORMAL

其他行为保持不变：

- journal_mode=WAL 保留。
- wal_autocheckpoint 保留。
- BEGIN IMMEDIATE、COMMIT、ROLLBACK 保留。
- prepare(effect) 与 SDK 发送的先后顺序保留。
- 事务失败仍然禁止该 Effect 进入发送。
- SQLite WAL-reset 安全版本门禁保留。

### 3.2 FULL 与 NORMAL 的风险边界

WAL 模式下，NORMAL 保留事务原子性、一致性和隔离；它不保证每次提交都在突然断电时持久化。进程崩溃与操作系统/设备突然掉电不是同一种故障。

降级成立的前提：

1. Journal 不作为下一 Boot 的恢复来源。
2. 重新启动后必须先获取完整实时柜台事实。
3. 通过柜台委托/成交事实和现有启动推断处理上一 Boot 可能已经发送的订单及日内状态。
4. 没有任何旁路模块把 Journal 文件当作跨 Boot 的唯一证据。
5. 用户接受在突然掉电时，当前 Boot 中最后若干次已提交事务可能丢失；不能把 NORMAL 描述成与 FULL 完全等价。

如果实际恢复流程依赖掉电前 Journal 中的某项信息，则该项应先迁移到正确权威来源，或暂时保留 FULL；不能通过弱化恢复来换性能。

## 4. WAL 版本门禁

保留 wal_runtime_supported() 与 validate_sqlite_runtime()。

原因：当前仍使用文件 SQLite + WAL，且 PR-2 后仍有跨进程只读 Journal 消费者。FULL 降为 NORMAL 并不等于 WAL 不再存在，也不能推导出 WAL-reset 安全版本门禁可以删除。

只有当 PR-4 已移除外部 Journal 读者，并且 PR-6 最终决定完全不使用 WAL 时，才重新评估该门禁。

## 5. 旧 Schema 迁移

Journal 当前包含 v1 原生事实表升级到 v2 的逻辑；新建临时 Journal 使用 v2，再通过 activate_time_schema() 在事务内激活 v3 时间 Schema。

v1→v2 迁移属于候选删除项，原因是当前 RuntimeSessionStorage 每次使用全新随机临时目录，不会重新打开旧 Boot 的文件。

实施时必须先证明：

- 所有生产 Journal 路径都来自当前 RuntimeSessionStorage。
- 启动流程不会按固定路径重新打开旧 Journal。
- CLI、测试、诊断和离线工具没有依赖旧 v1 Journal 文件。
- 旧路径不会作为用户数据导入。

若上述审计通过，可以删除 v1 接受分支和 _upgrade_native_facts()，只接受当前新建 Schema 版本。若无法证明，则暂时保留迁移函数；它不是主循环性能热点，不值得为了几行代码冒兼容风险。

v2→v3 的 activate_time_schema() 是当前时间状态启用合同，不是应当删除的旧迁移，必须保留。

## 6. 测试与验收

- 同一事务中的 checkpoint、events、receipts、native facts 和 effects 原子性不变。
- 注入 BEGIN、BODY、COMMIT 失败，确保不会继续发送。
- 发送前 prepare 失败时，SDK send 调用次数必须为 0。
- 发送后 SDK 返回成功/未知/异常时，现有状态语义不变。
- Workbench 在 Owner 写入期间能读取已提交回执。
- 并发只读连接与 WAL 写入测试继续通过。
- 正常进程退出后临时目录被清理。
- 模拟进程崩溃后新 Boot 使用不同目录和 Boot ID，不读取旧 Journal。
- SQLite 版本门禁保留且覆盖支持/不支持版本。
- 性能对比必须记录事务延迟 P50/P95/P99；若收益不明显，仍可因降低同步写成本保留 NORMAL，但不得声称已消除所有磁盘 IO。

## 7. 回滚

如果发现 NORMAL 造成不可接受的恢复风险，或现场数据证明断电持久性是必要合同，只需恢复 FULL；不要回滚其他已经验证的事务和状态机改动。
