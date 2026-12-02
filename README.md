# OnlineTrader

OnlineTrader 是一款独立的 Windows 期货交易桌面软件。默认以 **Standalone Trading Runtime** 作为运行与交付路径：交易执行器（Target Owner）与界面（Trading Workbench）进程解耦，统一由期货账户同步资金、持仓、委托与成交事实。

---

## 快速启动

### 1. 便携版 / 正式交付版

配置完整的便携版直接双击根目录的 `OnlineTrader.exe`。程序会：
1. 检查本机是否已有运行中的 Runtime（同一台 Windows 电脑最多运行一个 Runtime）；
2. 若无，则以 `DISARMED`（未启动策略）拉起唯一 Owner 并从柜台同步最新事实；
3. 打开或唤醒唯一的 Trading Workbench 窗口。

### 2. 源码开发入口

本机日常源码验证可直接运行桌面启动器（委托 [start-dev-runtime-workbench.ps1](file:///e:/online-trader/scripts/start-dev-runtime-workbench.ps1)）：

```powershell
# 自动选取桌面上版本号最高的 *-Runtime-Configured/runtime 作为配置与缓存目录
.\scripts\start-dev-runtime-workbench.ps1

# 或显式指定 runtime 目录
.\.venv\Scripts\python.exe -m online_trader.desktop.entrypoint --runtime-root <目录>
```

> [!NOTE]
> - 缺少有效 Runtime 配置时，默认入口将明确报错并退出，不会静默回落到 Legacy 路径。
> - `runtime run` 与 `--runtime-pipe` 仅保留为运维及高级附着入口；CLI 与公开 API 不提供交易下单或无人值守调度。

---

## 文档导航

| 文档 | 核心职责 |
| --- | --- |
| [HANDOVER.md](file:///e:/online-trader/docs/HANDOVER.md) | **项目交接文档**：架构全景、当前版本基线、模块地图、环境/发版交接清单、待办路线与排障速查 |
| [AGENTS.md](file:///e:/online-trader/AGENTS.md) | AI 开发约束、安全红线、授权与交付规范 |
| [architecture.md](file:///e:/online-trader/docs/architecture.md) | 系统整体架构、执行路径、可选算法与只读辅源边界及模块导航 |
| [runtime.md](file:///e:/online-trader/docs/runtime.md) | 交易运行时、统一订单风险与执行规划、全账户收敛、维护停机、行情健康与可选算法合同 |
| [strategy.md](file:///e:/online-trader/docs/strategy.md) | DSV 策略业务规范、参数基准与取证原则 |
| [workbench.md](file:///e:/online-trader/docs/workbench.md) | 桌面工作台组件化交互、参数面板、双行情对照、算法配置、只读报表导出、卡顿监控与生命周期 |
| [storage.md](file:///e:/online-trader/docs/storage.md) | 配置、临时执行库、WAL 一致性历史缓存与数据权威 |
| [testing.md](file:///e:/online-trader/docs/testing.md) | 编译检查、静态门禁、离线仿真 Profile、录盘回放场景引擎与独立验收方法 |
| [delivery.md](file:///e:/online-trader/docs/delivery.md) | 便携打包、可选算法出包开关、随包配置规范与 GitLab/极狐受管更新 |
| [diagnostics.md](file:///e:/online-trader/docs/diagnostics.md) | 诊断事件、UI 卡顿日志、盘后/退出上报与故障排查 |
| [plans/unified-order-execution.md](file:///e:/online-trader/docs/plans/unified-order-execution.md) | 已实施：统一订单风险核算（`order_risk.py`）与执行规划（`execution_planner.py`） |
| [plans/workbench-componentization.md](file:///e:/online-trader/docs/plans/workbench-componentization.md) | 已实施：Trading Workbench 组件化拆分（`desktop/workbench_ui/`） |
| [plans/runtime-lifecycle.md](file:///e:/online-trader/docs/plans/runtime-lifecycle.md) | 部分已实施（PR1–PR4A 已合入正式文档）：Runtime 生命周期解耦与维护停机 |
| [plans/optional-algorithmic-execution.md](file:///e:/online-trader/docs/plans/optional-algorithmic-execution.md) | 部分已实施（Phase 0–2 与 UI/指标/出包已落地，VWAP/POV 待实施）：可选算法执行模块 |
| [proposals/dual-market-feed-ctp-tq-20261129.md](file:///e:/online-trader/docs/proposals/dual-market-feed-ctp-tq-20261129.md) | 部分已实施（P0–P2 只读 CTP 旁路对照、有界录制与工作台监控面板已落地；P3 主源切换 `DUAL_SELECTED` 未开放）：CTP 与 TqSdk 双行情源方案 |

原始规格、DSV 用户确认记录与取证材料位于 `docs/specs/`、`docs/references/` 与 `docs/examples/`。
