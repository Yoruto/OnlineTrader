# OnlineTrader

OnlineTrader 是一款独立的 Windows 期货交易桌面软件，以 **Standalone Trading Runtime** 作为唯一生产运行与交付路径：交易执行器（Target Owner）与桌面工作台（Trading Workbench）进程解耦，统一以期货账户为资金、持仓、委托与成交的唯一权威。

---

## 快速启动

### 1. 便携版 / 正式交付版

配置完整的便携版直接双击根目录的 `OnlineTrader.exe`。程序会：
1. 检查本机是否已有运行中的 Runtime（同一台 Windows 电脑最多运行一个 Runtime）；
2. 若无，则以 `DISARMED`（未启动策略）拉起唯一 Owner 并从柜台同步最新事实；
3. 打开或唤醒唯一的 Trading Workbench 窗口。

### 2. 源码开发入口（Windows / Python 3.13 `.venv`）

本机日常源码验证可直接运行桌面启动器（委托 [start-dev-runtime-workbench.ps1](scripts/start-dev-runtime-workbench.ps1)）：

```powershell
# 自动选取桌面上版本号最高的 *-Runtime-Configured/runtime 作为配置与缓存目录
.\scripts\start-dev-runtime-workbench.ps1

# 或显式指定 runtime 目录（两种入口等价）
.\.venv\Scripts\online-trader-desktop.exe --runtime-root <目录>
.\.venv\Scripts\python.exe -m online_trader.desktop.entrypoint --runtime-root <目录>
```

日常源码改动后的只读静态检查：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m compileall -q src tests qa
.\.venv\Scripts\python.exe -X utf8 scripts\static_gate.py
```

> [!NOTE]
> - 缺少有效 Runtime 配置时，默认入口将明确报错并退出，不会静默回落到 Legacy 路径。
> - `online-trader`（只读 CLI）、`runtime run` 与 `--runtime-pipe` 仅保留为只读查询、运维及高级附着入口，不提供交易下单或无人值守调度。

---

## 文档导航

| 文档 | 核心职责 |
| --- | --- |
| [HANDOVER.md](docs/HANDOVER.md) | 启动入口、任务导航、未决事项与版本核实 |
| [AGENTS.md](AGENTS.md) | AI 与工程师开发规范、安全红线、授权门禁与交付约束 |
| [architecture.md](docs/architecture.md) | 系统分层、生产与隔离 QA 路径、完整模块地图与跨模块禁止越权边界 |
| [runtime.md](docs/runtime.md) | Standalone 非阻塞交易原则与二元归属、订单风险/执行规划、全账户收敛、行情健康、维护停机、可选算法与跨日授权 |
| [day-rollover.md](docs/day-rollover.md) | 换日授权重置、旧委托核对与迟到成交归属 |
| [occam-review](.agents/skills/occam-review/SKILL.md) | 设计、改动、提交及存量模块的复杂度审查 |
| [strategy.md](docs/strategy.md) | DSV 策略业务规范（B01–B20）、参数基准与已批准行为差异 |
| [workbench.md](docs/workbench.md) | 桌面工作台（`workbench_shell/` + `workbench_ui/`）、CommandBus、参数中心、双行情监控、算法配置、只读报表与卡顿监控 |
| [storage.md](docs/storage.md) | 柜台权威、临时 Journal、本机人工来源库、WAL 历史缓存与 SimNow 结算单同步、合约目录缓存与凭证协议 |
| [testing.md](docs/testing.md) | 静态门禁、分层离线 Profile、录盘回放场景引擎、测试清单与独立验收规范 |
| [delivery.md](docs/delivery.md) | 便携打包、安全扫描、可选算法出包开关、受管更新切换与极狐/GitLab 发布 |
| [diagnostics.md](docs/diagnostics.md) | 旁路诊断事件、脱敏规则、盘后/退出上报与关键排障链路 |
| [plans/optional-algorithmic-execution.md](docs/plans/optional-algorithmic-execution.md) | 活跃设计文档：可选算法执行（Adaptive + TWAP 已落地；VWAP / POV 待实施） |
| [proposals/dual-market-feed-ctp-tq-20261129.md](docs/proposals/dual-market-feed-ctp-tq-20261129.md) | 活跃设计提案：CTP + 天勤双行情源（P0–P2 已落地；P3 主源切换 `DUAL_SELECTED` / P4 故障转移待验收） |

原始 G0 规格、DSV 业务参考数据与取证材料位于 `docs/specs/`、`docs/references/` 与 `docs/examples/`。
