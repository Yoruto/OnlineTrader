# OnlineTrader 全市场景仿真测试套件（10 大业务领域）

## 客户闭环改造

[dev54 基线](expected/dev54-baseline.json)固定旧版提交、测试清单及录盘身份。需要实测比较时，在两个候选上用同一版变异目录运行基线与变体，并复核实际检出。测试退役按 [覆盖映射](../../e2e/coverage-map.json)保留替代证据和独立审批。

- **参数保存与重启（D8-01）**。通过真实 Workbench 合约编辑和保存路径从 5 手改为 2 手。测试经 QA Owner 公共管道附着，用生产配置仓库保存覆盖文件。第二次只传原运行目录，让生产配置加载器重新读盘。两次核对实际出站委托和模拟柜台平仓。生产桌面启动器的开户和外部连接编排属于后续整合。
- **周末后日报（D7-REPORT）**。分别用完整日历和仅当日日历处理 O001–O006。核对活动委托集合，操作 Qt 报表窗的导出按钮并重新读取 CSV 与 XLSX 行。当前场景从网关归属和报表窗入口执行，完整 Workbench IPC 发布及冷启动串联属于后续整合。无法确认日期归属的输入按 `NEEDS_REVIEW` 保留。
- **十日录盘连续性（D10-RECORDED-CONTINUITY）**。同一离线 Owner 和账本沿显式交易日日程推进。保留录盘来源、逐日摘要和断言轨迹。首日使用录盘，后续天使用记录种子的派生行情，通道故障在独立通道层注入。当前用例覆盖回放和换日连续性。十日逐日客户操作、源码升级及跨 boot 报表持续核对尚待接入。

### 16 项验收映射

| 客户业务 | 当前相关入口 | 后续整合 |
| --- | --- | --- |
| 启动与登录 | D8、DesktopE2E | 源码常规启动、模拟 SDK 登录 |
| 配置与参数 | D8-01、params_001 | 源码升级、失败恢复 |
| 行情与时间 | D1、十日连续性 | 扩展录盘覆盖及节假日 |
| 开仓策略 | D2、D8-01 | 组合过滤与实际出站校核 |
| 平仓策略 | D4/D5、D8-01 | 保护触发后的全链路核验 |
| 委托执行 | D3、未知及撤单场景 | 撮合与原生事实组合 |
| 人工交易 | D4/D9 | 人工开仓接入 SDK 桥 |
| 账户收敛 | D4/D7 | 跨 boot 收敛与柜台事实 |
| 风险控制 | D5/D6 | 独立核对资金与限额 |
| 交易日切换 | D7、十日连续性 | 多日权威日历和历史结算配合 |
| 故障恢复 | D8、FaultE2E | 同一运行目录异常重启 |
| 数据持久化 | D8-01、历史缓存场景 | 源码切换前后真实数据核对 |
| 历史数据 | D8-08 | 多日结算单与导出闭环 |
| 报表及统计 | D7-REPORT、D10 | 班后日报与最终全量对账 |
| 桌面交互 | DesktopE2E、D8-01 | 自助恢复及首次使用 |
| 性能与长期运行 | D10、十日连续性 | 十日客户操作、界面及资源采样 |

保留快速 `ReleaseGate` 和单场景调试入口。正式候选单独运行 `FullMarket10D`。当前各场景自身的通过记录仅证明对应入口和检查点的结果。

本目录保存基于 **Layer A 全天 10 合约 6 交易所合成行情**（`qa/fixtures/market/synthetic/2026-11-25-fullmarket-v1/`）与 **Layer B 交易事件及多日辅助数据**（`qa/fixtures/trading_events/`、`qa/fixtures/multiday/2026-12-rollover-v1/`）构建的端到端业务场景集合。

## 十大业务领域覆盖

| 模块 | 领域 | 优先级 | 核心验证内容 |
| --- | --- | --- | --- |
| `domain_01_market_time.py` | 1. 行情与时间 | P0 | 10 合约同步、早盘跳空、窄幅横盘、V 形反转、宽点差/薄流动性、L5 vs L1、独立通道断流/乱序恢复、集合竞价与首分钟、涨跌停单边盘口、跨交易所休市错峰、跨 00:00 同交易日、单合约缺失隔离 |
| `domain_02_strategy_lifecycle.py` | 2. 策略运行 | P0 | 正常开仓与无信号静默、同分钟机会消费、信号后立即反转止损、已有同向仓开仓宽松补仓、策略反向先平后开、多合约同轮共振、盘口缺失与休市隔离 |
| `domain_03_order_execution.py` | 3. 委托执行 | P0 | 四交易所参数化部分/全成矩阵（SHFE/DCE/CZCE/CFFEX）、报单拒单恢复、撤单确认与撤单在途迟到成交、回报延迟 8 秒超时释放与迟到重绑、成交先于委托到达及重复去重、价格偏离未成交与并发占量 |
| `domain_04_position_management.py` | 4. 持仓管理 | P0 | 二元归属（非人工持仓/挂单在启动后统一收敛，自有持仓受保护且无第三归属分类）、真实 UI 按钮人工部分减仓与余仓保持、SHFE 今昨分桶 vs DCE 合并桶路由、收盘前 20 秒强平（`TradingCalendar force_close_at_end`）无过夜残仓 |
| `domain_05_risk_control.py` | 5. 风险控制 | P0 | 固定止损止盈、80% 盈利保护与移动回撤、日内目标次数/亏损上限阻断新开、限仓后仍放行止损平仓 |
| `domain_06_account_funds.py` | 6. 账户与资金 | P0 | 保证金/冻结保证金/手续费（含 CFFEX 平今）/多笔均价/已实现与浮动盈亏闭环、可用资金不足拦截、快照与成交不一致时核心平仓非阻塞 |
| `domain_07_trading_day_rollover.py` | 7. 交易日切换 | P0 | 12-07 夜盘归属 12-08 与 12-04 隔离、跨自然日 00:00 不换日、真正换日强制 `NOT_STARTED` 并清空昨日人工保护、跨日遗留 `ALIVE` 委托按完整快照裁决 |
| `domain_08_persistence_recovery.py` | 8. 持久化与恢复 | P0 | 参数保存与重启持久化一致、强退重启以柜台快照安全恢复、断线重连同步恢复、历史结算单幂等补录去重 |
| `domain_09_ui_operations.py` | 9. UI 与用户操作 | P0 | 真实 Qt 工作台参数热保存、委/成/持仓同步显示、告警提示产生与恢复闭环、真实按钮手动平仓与暂停 |
| `domain_10_stats_performance.py` | 10. 统计与性能 | P1 | 交易次数/盈亏/均盈均亏/单手均亏统计与多日归属、10 合约全天 18 小时连续回放、高并发 Tick 下真实 Qt 工作台刷新无卡顿 |

## 运行方式

通过统一验收入口运行 `FullMarket10D` Profile：

```powershell
.\.venv\Scripts\python.exe -X utf8 qa\test_runner.py --profile FullMarket10D
```

或使用子套件命令行单独执行全部/指定领域（输出明细报告）：

```powershell
.\.venv\Scripts\python.exe -X utf8 qa\scenarios\fullmarket\run_suite.py --report output\qa\fullmarket-suite-report.json
```

仅运行指定领域（如领域 1 和领域 7）：

```powershell
.\.venv\Scripts\python.exe -X utf8 qa\scenarios\fullmarket\run_suite.py --domain domain_01 --domain domain_07
```

## 离线宿主边界说明

- **纯离线宿主与 `MANUAL_OPEN`（`buy` / `sell` 按钮）边界**：`QADesktopHost` 与 `OfflineTargetOwnerProcess` 以 `DEV:` + `OFFLINE` 构造 `DsvSession`，此时 `DsvSession._sdk_port` 为 `None`；由于 `MANUAL_OPEN` 在执行前需要通过 `DsvSdkAdapter.check_manual_open()` 核对账户同步、涨跌停/步长、开仓权限及资金预算，纯离线 `OFFLINE` 宿主会显式返回 `E_AUTH`（“人工开仓仅接受工作台的逐笔委托”）。生产环境使用真实 `DsvSdkAdapter` 时无此拦截；若后续需在离线 QA 中直接测 `MANUAL_OPEN`，应使用 `DsvSdkAdapterBridge`（`qa/scenario_engine/sdk_bridge.py`），如需经 `DesktopWorkbenchDriver` 驱动 Qt 弹窗，还需将单弹窗处理扩展为连续 4 个弹窗确认。同环境下的 `MANUAL_CLOSE`（`close` 按钮）、`ARM_ENTRIES` 与 `PAUSE_NEW_ENTRIES` 不依赖 `_sdk_port`，可直接在离线宿主流畅运行。
