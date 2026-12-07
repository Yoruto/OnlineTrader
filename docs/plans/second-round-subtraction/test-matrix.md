# 第二轮减法计划：跨 PR 验收矩阵

本文为 PR-1 至 PR-6 的统一验收索引。各 PR 仍应保留自己的单元测试和针对性回归，不以本表替代模块测试。

## 1. 核心交易不变量（所有 PR 都必须通过）

| 场景 | 预期 |
|---|---|
| 策略未启动 / NOT_STARTED | 不自动开仓、不自动平仓、不自动撤单 |
| Owner 正常运行 | 只有一个 SDK 交易连接和发单者 |
| prepare(effect) 事务失败 | 不调用 SDK send |
| SDK send 结果未知 | 保留 UNKNOWN / SEND_POSSIBLE 责任，不盲目补单 |
| 撤单未确认 | 继续保留占量，不并行重复报单 |
| 迟到 ORDER/TRADE 回报 | 正确重绑已有订单，不制造重复订单 |
| 跨交易日 | 按现有日内合同重置策略状态，不恢复上一交易日策略意图 |
| 本机人工来源明确 | 正常保护本机当日人工仓 |
| 人工来源无法证明 | 按非人工处理，不引入额外恢复人工仓状态 |
| 历史缓存/CTP 辅助不可用 | 不阻断 Owner 的策略和风控 |

## 2. PR-1：安全清理

- [ ] _belongs_to_trading_day 无调用且删除后无消费者。
- [ ] has_prior_day_force_close 从 inference 接口、SDK facts 和 fact signature 完整移除。
- [ ] Startup inference fixture 输出与修改前完全一致。
- [ ] 成交归属、K 线归属、FIFO、开仓次数、止损统计和保护基线测试通过。
- [ ] ManualOrderOrigins 文档与当前代码降级行为一致。
- [ ] Wheel 不含 resources/schema.sql。
- [ ] Wheel 仍含所有运行时需要的 JSON Schema。

## 3. PR-2：Journal

- [ ] FULL → NORMAL 后事务原子性不变。
- [ ] BEGIN/BODY/COMMIT 故障注入通过。
- [ ] prepare 失败不发单。
- [ ] Owner 写入期间 Workbench 可读取已提交回执。
- [ ] WAL 只读连接与单写者并发测试通过。
- [ ] 新 Boot 使用全新临时目录和 Boot ID。
- [ ] 不从上次 Boot Journal 恢复。
- [ ] SQLite 版本门禁保留且覆盖支持/不支持版本。
- [ ] v1 迁移删除前已证明生产路径不会复用旧 Journal。

## 4. PR-3：历史账单

### 数据权威

- [ ] 当日资金/持仓/委托/成交只来自实时柜台投影。
- [ ] 当日实时快照不写入 account-history.db。
- [ ] 历史数据只来自官方结算单。
- [ ] 不用盘中资金覆盖官方结算资金。
- [ ] 历史委托不再由 broker snapshot 伪装成官方历史委托。

### 主键和幂等

- [ ] 同一交易日、不同交易所、同 trade_id 的成交可共存。
- [ ] 同一交易日、同合约、同 trade_id、不同 direction 的成交可共存。
- [ ] 同一交易日、同合约、同 trade_id、不同 offset 的成交可共存。
- [ ] 同一完整业务键重复导入只保留一条并按权威数据更新。
- [ ] contract_id 必须带交易所前缀。
- [ ] positions 以 (trading_day, contract_id) 唯一。
- [ ] funds 以 trading_day 唯一。

### 交易日和同步

- [ ] 最近 N 个历史交易日排除当前交易日。
- [ ] T-1 按权威交易日历计算。
- [ ] 无完整日历时不使用周一至周五猜测。
- [ ] COMPLETE_EMPTY 与 FAILED 区分。
- [ ] 多日部分成功能显示 PARTIAL 和失败日期。
- [ ] CTP 结算单单次解析结果被三个类别复用。
- [ ] CTP 查询遵守 1 req/s 限流。
- [ ] 重复点击不会并发发起重复历史查询。
- [ ] 用户显式全量同步按交易日历分批执行。

### Owner 隔离

- [ ] 历史 DB 写入不在 Owner tick。
- [ ] 历史同步失败不影响 Owner 启动。
- [ ] 历史查询/导出慢 IO 不影响报单和风控。
- [ ] 历史 UI 按钮真实调用同步 Worker，不只是 reconcile 后刷新。

## 5. PR-4：ViewProcess

- [ ] 常规运行没有 runtime-view-process 子进程。
- [ ] Workbench 直接读取 Owner WorkbenchPublication。
- [ ] Workbench 直接读取 Owner AccountPublication。
- [ ] Workbench 命令直接到 Owner ControlServer。
- [ ] 命令白名单在 Owner 端校验。
- [ ] 账户、Boot、Scope、Revision 校验不弱化。
- [ ] 重复 command_id + 相同内容返回原回执。
- [ ] 重复 command_id + 不同内容拒绝。
- [ ] Workbench 退出不影响 Owner 交易。
- [ ] Owner 重启后 Workbench 检测到 Boot 变化并重新同步。
- [ ] 错误 PID、错误 SID、错误账户无法读取账户数据或发送命令。
- [ ] 历史查询、日志读取和导出不进入 Owner 同步处理路径。
- [ ] operator_api 不再打开 Journal，也不保留 Legacy ledger_scope/authority 查询。

## 6. PR-5：ManualOrderOrigins

- [ ] 当日人工来源写入内存立即生效。
- [ ] SQLite 正常时，同日重启可读取当前日记录。
- [ ] SQLite 损坏/锁定/路径不可用不阻断 SDK 报单。
- [ ] 不再通过 exchange_order_id alias 恢复来源。
- [ ] 无精确订单 ID 证据时按非人工。
- [ ] 交易日切换后旧人工来源失效。
- [ ] 清理旧日数据不会误删当前交易日。
- [ ] 人工开仓、人工平仓和 close_budget 原有测试通过。

## 7. PR-6：Journal 内存化

- [ ] 全仓不存在 Journal 外部进程读者。
- [ ] Journal 文件路径没有外部消费者。
- [ ] 内存 Journal 事务原子性和发送前提交不变。
- [ ] 断电/进程崩溃后的恢复不依赖 Journal。
- [ ] WAL 相关设置和版本门禁只在不再使用 WAL 时删除。
- [ ] 如果没有可测收益，明确选择不内存化。

## 8. 发行与现场回归

- [ ] 打包文件中无 G0 schema.sql。
- [ ] 所有 JSON Schema、配置默认值和可选算法资源仍在发行包中。
- [ ] TQKQ 与 SimNow 各完成一轮启动、重连、交易日切换和关闭测试。
- [ ] CTP 辅助行情关闭时无额外进程/线程/订阅开销。
- [ ] 可选算法关闭时不导入可选算法包。
- [ ] 历史同步在 CTP 不可用时明确降级，不阻断交易。
- [ ] UI 不出现用户无法自行处理的新增 Error/Warning。
- [ ] 最终更新 architecture.md、runtime.md、storage.md 和 delivery.md。
