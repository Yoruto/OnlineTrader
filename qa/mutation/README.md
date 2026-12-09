# OnlineTrader 业务缺陷检出审计

目录包含 53 个可执行的业务变体，覆盖交易日、成交、配置、人工归属、平仓、换日、重连、费用和导出。每个变体记录违反的公开合同和待观察的业务错误。代码锚点供注入者使用。

## 执行

1. 独立测试者先依据公开合同、数据格式和脱敏事实记录预期结果。日期族区分完整日历、重启只有当日日历、明确原生日期、仅原生时间和日期证据不足。未证实的业务语义登记为 `NEEDS_REVIEW`。
2. 获得本次离线测试授权后，固定候选完整 SHA。运行器先执行未变异基线，再为每条变体创建独立 Git 检出、替换一个唯一锚点并使用同一测试入口。基线未通过时停止变异运行。
3. 核对候选、测试资产、实际执行 ID 和新增断言失败。对于漏检，复核变体是否实际产生错误，并用独立事实记录缺少的观察点。环境、可达性、等价性或偶发失败不清楚时，保持待复核。

```powershell
$python = '.\.venv\Scripts\python.exe'
& $python -X utf8 -m qa.mutation.runner list
$candidate = git rev-parse HEAD
& $python -X utf8 -m qa.mutation.runner run dev54-pilot --candidate $candidate --executor independent-test --defect DATE-03 --defect REPORT-08 --defect AUTH-01 --authorize-offline
```

省略 `--defect` 选择全部变体。默认 Profile 为 `ReleaseGate` 和 `FullMarket10D`，可重复传入 `--profile` 或 `--defect`。`--timeout` 默认每个 Profile 1800 秒。每次运行使用新 ID。输出位于 `output/mutation-audit/<run-id>/`，包含基线和变体候选标识、实际测试 ID、变体 diff、日志、原始结果和失败场景报告。退出码 0 表示执行结束且无工具错误，1 表示存在无效变体或执行缺口，2 表示运行被阻塞。

隔离副本只检出候选的 Git 跟踪内容，使用单独的用户和临时目录、白名单环境变量及 Python 回环网络限制。使用断外网的隔离 Windows 环境可以覆盖原生进程的网络隔离。候选需为可复查的已提交版本，工作区的未提交变更可继续保留。

## 复核与评分

| 状态 | 含义 |
| --- | --- |
| DETECTED | 出现可识别的新断言失败，等待业务复核 |
| SURVIVED | 测试结果与基线一致，等待确认变体确实造成业务错误 |
| CAUGHT / MISSED | 已独立核对的检出 / 漏检 |
| INVALID / ERROR / NOT_RUN | 锚点歧义或无法编译、执行证据不完整或环境失败、未执行 |
| EXCLUDED | 核对后确认等价、不可达或不属于本次合同范围 |

复核 JSON 写入 `audit_sha256`（`audit.json` 的 SHA-256）和 `decisions`。每个决定按变体 ID 保存，含 `decision: CONFIRM` 或 `EXCLUDE`、独立复核者 `reviewer` 和依据 `basis`。依据列出合同、独立事实、匹配的测试 ID 和证据，漏检项应写明真实错误与观察缺口。

```powershell
& $python -X utf8 -m qa.mutation.runner report dev54-pilot --review $reviewJson
```

业务检出率为 `CAUGHT / (CAUGHT + MISSED)`。分母为零时为空值。`summary.json` 保留其他状态与各 Profile 的结论。发布审计结果时同时报告候选、Profile、基线跳过数、有效分母和待复核数量。先按漏检改善输入或断言，再用相同变体证明改进。合并或删除用例应保留有效检出能力，并按 [覆盖映射](../e2e/coverage-map.json) 独立复核。

## ReferenceOracle 与 FullMarket10D 静态走读

- [ReferenceOracle](../e2e/oracle.py) 从 FakeBroker 快照与测试者给定的目标、权限、版本推导状态，核对 Workbench 投影和出站委托。[持仓](../scenarios/fullmarket/domain_04_position_management.py)与 [UI](../scenarios/fullmarket/domain_09_ui_operations.py)领域已有实际接入。
- [恢复场景](../scenarios/fullmarket/domain_08_persistence_recovery.py)使用生产查询核对历史缓存幂等和官方修订。[统计场景](../scenarios/fullmarket/domain_10_stats_performance.py)的平均盈亏和部分跨日数值只断言独立账本或 fixture，生产报表与 CSV/XLSX 的实际检出边界待 REPORT 和 DATE 变体验证。
- [独立账本](../trading_events/ledger.py)复用生产 `decimal_text` 做数值文本转换。针对费用、价格、精度的预期应直接从独立十进制运算和公开口径获得。
- 多日对账按柜台原生 ID、确认交易日、方向和数量逐行核对。重启仅有当日日历时，分别比较活动委托监控视图和日期限定报表。未知日期的监控可见性无法证明当日报表归属。
