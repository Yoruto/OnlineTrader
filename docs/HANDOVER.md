# OnlineTrader 项目交接

## 启动与开发环境

在 Windows 开发环境中运行 `online-trader-desktop --runtime-root <目录>`，配置完整的便携版直接双击 `OnlineTrader.exe`。统一入口附着或启动 Standalone Owner，再打开工作台。连接账户须取得本次授权。开发脚本和环境要求见 [快速启动](../README.md) 与 [pyproject.toml](../pyproject.toml)。

## 按任务定位

| 任务 | 业务合同与工作入口 |
| --- | --- |
| 设计方案、模块边界与减法审查 | [架构](architecture.md) · [occam-review](../.agents/skills/occam-review/SKILL.md) |
| 交易变更与回归风险审查 | [开发规范](../AGENTS.md) · [trading-change-review](../.agents/skills/trading-change-review/SKILL.md) |
| Owner、订单执行、持久化与换日 | [运行时](runtime.md) · [存储](storage.md) · [换日](day-rollover.md) · [standalone-runtime-dev](../.agents/skills/standalone-runtime-dev/SKILL.md) |
| 策略规则与冻结 DSV 对照 | [策略](strategy.md) · [dsv-parity-review](../.agents/skills/dsv-parity-review/SKILL.md) |
| 工作台、命令与界面恢复 | [工作台](workbench.md) · [workbench-ui-dev](../.agents/skills/workbench-ui-dev/SKILL.md) |
| 现场故障与日志反查 | [诊断](diagnostics.md) · [live-trading-diagnostics](../.agents/skills/live-trading-diagnostics/SKILL.md) |
| 已授权测试、打包与发布 | [测试入口与独立验收](testing.md) · [交付物与发布流程](delivery.md) |

## 未决事项

- 双行情固定为 TQ 权威、CTP 只读旁路观察；不推进主源切换或自动故障转移。[历史双行情提案](proposals/dual-market-feed-ctp-tq-20261129.md)
- 可选算法保持现有 Adaptive 定价与 DIRECT/TWAP 调度，算法执行扩展冻结；VWAP、POV 不在当前开发范围内。[历史算法计划](plans/optional-algorithmic-execution.md)
- Journal 内存化仍属评估项。[第二轮减法计划](plans/second-round-subtraction/README.md)
- 交付签名、升级配置兼容性预检及属性或变异测试扩展仍待需求与收益评估。

## 核实版本与交付状态

源码以 `git rev-parse HEAD` 与 `git status --short` 确认提交和未提交差异。运行中的版本可从工作台「关于 OnlineTrader」或诊断包查看。交接制品时核对构建清单、最终文件的 SHA-256 和对应验收记录。凭据位置与交付授权见 [开发规范 §4–5](../AGENTS.md)。
