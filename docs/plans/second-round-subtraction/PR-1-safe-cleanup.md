# PR-1：无行为变化的安全清理

## 1. 目标

清理可以通过源码确认的死代码和错误文档，并移除不应进入产品 Wheel 的 G0 SQL 规格文件。PR-1 不改变交易行为，不调整数据库运行时结构，不触碰人工来源库的迁移。

## 2. 修改范围

### 2.1 删除启动推断死代码

文件：src/online_trader/dsv_runtime/startup_inference.py

- 删除 _belongs_to_trading_day()。
- 保留仍被使用的 _classify_trading_day_attribution()。
- 删除 infer_startup_symbol_state() 中未使用的 has_prior_day_force_close 参数。
- 保留启动推断的 K 线/成交归属、FIFO、开仓次数、止损统计和保护状态恢复。

文件：src/online_trader/dsv_runtime/sdk_adapter.py

- 删除 _collect_startup_facts() 中仅为上述无用参数准备的 has_prior_day_force_close 默认值和日历扫描。
- 删除事实签名中对应字段。
- 删除所有仅用于传递该字段的中间数据。
- 不得顺带删除 session_windows、交易日历完整性、K 线覆盖证据或成交归属字段。

实施前再次全仓搜索 _belongs_to_trading_day、has_prior_day_force_close，确认调用点、测试和序列化结构。若发现新的真实消费者，先判断是否只是旧字段透传，不得机械删除。

### 2.2 修正 ManualOrderOrigins 文档

文件：docs/storage.md

当前文档描述与实际代码不一致：文档称新人工开仓如果无法先落盘来源证据则会在报单前拒绝；当前 sdk_adapter.py 的行为是：

1. 先把来源写入当前进程的 ManualOrderOrigins 内存字典。
2. 再尽力写入本机 SQLite。
3. 若 SQLite 写入失败，发出 MANUAL_ORIGIN_RECORD_DEGRADED 诊断。
4. 不因这个旁路存储错误阻断 SDK 报单。

文档应明确写成“内存先登记、SQLite 尽力持久化；持久化失败不阻断交易；若进程重启后缺少可证明记录，则按非人工处理”。

本 PR 只修正文档，不改变该行为，也不在本 PR 删除 31 天保留、别名恢复或损坏隔离逻辑。

### 2.3 移除 G0 SQL 规格的产品打包

文件：pyproject.toml

当前 [tool.setuptools.package-data] 包含 resources/*.sql。资源目录中 schema.sql 是 G0 规格/参考文件，不是当前产品运行时数据库初始化脚本。

修改为只打包运行时实际需要的 JSON 资源，不再把 schema.sql 放入 Wheel。

必须保留：
- ipc.schema.json
- runtime-ipc.schema.json
- workbench-ipc.schema.json
- protection plan 的各版本 Schema
- 其他当前代码实际读取的 JSON 资源

不删除仓库中的 resources/schema.sql；只是从产品发行包移除。

## 3. 不在本 PR 修改

- dsv_storage/journal.py 的 WAL、FULL、SQLite 版本门禁和 Schema。
- account-history.db 的任何表或写入行为。
- ManualOrderOrigins 的物理表结构、保留期限、别名匹配和损坏恢复。
- ViewProcess、ControlServer 或 IPC。
- 策略启动恢复的任何业务规则。

## 4. 测试与验收

1. 全仓搜索确认死代码名称不再出现（文档中的历史说明可例外，但建议也清理）。
2. 启动推断单元测试继续覆盖当日成交归属、分钟 K 线归属、FIFO、开仓次数、止损和保护基线。
3. 对比修改前后同一组 startup inference fixture 的输出，要求完全一致。
4. 执行完整 DSV Runtime 单元测试和 Standalone contract tests。
5. 构建 Wheel，检查 Wheel 内不存在 online_trader/resources/schema.sql。
6. 检查所有运行时所需 JSON Schema 仍在 Wheel 中且可正常加载。
7. 检查 docs/storage.md 对 ManualOrderOrigins 写入失败行为与代码一致。

## 5. 完成条件

- 只删除确认没有消费者的死代码。
- 启动推断业务输出不变。
- ManualOrderOrigins 的真实降级行为被准确记录。
- G0 SQL 规格仍保留在仓库，但不再被产品打包。
- 无数据库迁移、无交易行为变化。
