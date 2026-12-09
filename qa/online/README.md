# OnlineTrader 在线验收入口

[PR #112 的验收方案](../../docs/plans/dev53-online-full-acceptance.md)定义场景、预期和矩阵。[场景目录](manifest.json)提供可执行清单。按第一阶段选择 `OnlineDesktop`，用 `OnlineFullAcceptance` 编排全部 138 个场景族。

运行器以独立验收者提交的证据为输入。真实点击使用 Windows Workbench 常规入口，柜台事实使用独立获准终端，隔离故障由获准执行者操作。UI Automation 探针可补充 Qt 控件可访问性证据。验收者按合同写事前预期并判断实测差异。在线运行受本次授权约束，脚本参数仅记录已获授权。

## 建立计划

从仓库根目录执行。以下命令只读取候选和验收目录。

```powershell
$runner = '.\.venv\Scripts\python.exe'
$run = 'dev53-desktop-01'
$dir = "output/online-acceptance/$run"
New-Item -ItemType Directory -Path "$dir/files" -Force | Out-Null
& $runner -X utf8 -m qa.online.runner plan OnlineDesktop | Set-Content -Encoding utf8 "$dir/plan.json"
& $runner -X utf8 -m qa.online.runner identity
& $runner -X utf8 -m qa.online.runner describe A01-01
```

填写 `candidate` 的 `head` 和 `tree_sha256`。最终制品使用 `entry: portable`，用 `identity --artifact <最终交付文件>` 计算并填入 `artifact_sha256`。冻结同一份本地候选源码与最终制品。填写 Windows、SDK、fixture、脱敏测试者标识，并根据方案 §6 逐族枚举实际参数组合。未完成枚举保留 `enumerated: false`。通道确认不支持的组合仍列为实例，给出独立依据后记 SKIP。

例如在 `A01-01` 的 `instances` 加入如下实例。文件、时间和支持矩阵均由独立测试者按当次环境填写。

```json
{
  "suffix": "SimNow-Win11-Portable-Flat",
  "channel": "SIMNOW_REGULAR",
  "account_alias": "sim-a",
  "parameters": {"windows": "11", "entry": "portable", "starting_position": "flat"},
  "entrypoint": "双击验收目录中的 OnlineTrader.exe",
  "preconditions": "独立柜台核对空仓且无活动委托，记录启动前进程",
  "expected": "files/A01-01-expected.md",
  "timeout_seconds": 60,
  "extra_permissions": []
}
```

`OnlineReadOnly` 涵盖只读观察和报表取数。全局 Profile 之外还可单独选择 `OnlineSmoke`、`OnlineTrading`、`OnlineHistory`、`OnlineFault`、`OnlineChaos`、`OnlineEndurance`、`PortableAcceptance`。后者须使用最后一份实际交付文件。

## 操作前核对

固定 `plan.json` 后，再按 §2 核对模拟身份与独立柜台查询能力。每个政策值使用实际获准的上下限，记录于仓库外或忽略的私有路径。授权 JSON 字段如下。

| 字段 | 内容 |
| --- | --- |
| `candidate`、`instances` | 计划里的完整候选对象及本次获准的实例 ID 数组 |
| `approval_ref`、`isolated` | 当次授权记录标识，环境隔离时填 true |
| `account_aliases` | 模拟账号别名到通道映射。通道支持 TQKQ、SIMNOW_REGULAR、SIMNOW_7X24 |
| `permissions` | 当次明确允许的 connect、trade、fault。实例所需权限见 `describe`，额外动作写入 `extra_permissions` |
| `contracts`、`limits` | 实际交易合约白名单及五项整数预算 `single_order_lots`、`symbol_position_lots`、`total_position_lots`、`submits`、`cancels` |
| `start_at`、`end_at`、`max_observation_age_seconds` | 带时区的当次运行窗口和前置柜台采样最大年龄 |
| `observer`、`cleanup_plan` | 独立柜台观察源与人工接管方案。多账户场景应列出每个参与账户的授权和独立起止快照 |

前置 `observation` JSON 使用 `account_alias`、`channel`、`trading_day`（ISO 日期）、`observed_at`（带时区）、`simulation_verified`、`independent`、`unexpected_activity`、`observed_symbols`（当前持仓和活动委托的合约数组）、`exposure`（与 limits 同形状）、`evidence`（相对运行目录的原始脱敏快照）。开平数量及额度由观察者按相同口径持续核对，`submits`/`cancels` 从当次授权窗口起累计，包含已发但未确认的请求。该工具在登记和收集结果时检查预算。操作中如丢失独立观察、出现意外委托、无法确认数量或接近获准预算，操作者先停止新的动作并按获准方案核对和清理。

```powershell
$case = 'A01-01@SimNow-Win11-Portable-Flat'
& $runner -X utf8 -m qa.online.runner begin $run $case --authorize-live --authorization $auth --observation $before --artifact $package
```

源码验收省略 `--artifact`。操作人员一次只做一个实例，保留程序的开始记录。跨交易日和稀有事件应提前规划合理时窗。等候截止仍未真实触发记 NOT_RUN。已经开始的实例保留清理证据。若发现 P0 或账户处置未完成，置 `stop_new_actions: true` 并停止后续实例。

## 记录结果

所有附件预先脱敏后存入 `files/`。可选探针只读指定 Workbench PID 的 UI Automation 控件类型，采样上限 256 项、超时 10 秒。该采样可用于定位 Qt 控件可访问性缺口，界面断言仍需实际操作、结果和脱敏截图。

```powershell
& $runner -X utf8 -m qa.online.runner observe-ui $workbenchPid | Set-Content -Encoding utf8 "$dir/files/workbench-uia.json"
```

- PASS 提交 `status`、`finished_at`（带时区）、`trading_day`、`configuration`（脱敏有效版本）、`timeline`（实际操作、时间和判定）、`triggered: true`、`independent_review: true`、`cleanup_verified: true`、`stop_new_actions: false`。提交与前置观察同形状的 `after`，以及 `evidence` 中的 `broker`、`runtime`、`workbench`、`specialized`、`cleanup` 五个文件引用。必须逐条填写 `invariants` 的 I01–I12，填 `PASS` 或 `N/A: 理由`。
- FAIL 记录实际执行的 `finished_at`、`trading_day`、`configuration`、`timeline`、`triggered`、具体 `reason` 与 `failure_evidence`。已确认清理时将清理凭证写入 `evidence.cleanup`，并记录是否允许继续。
- SKIP 记录 `reason` 和 `unsupported_evidence`。NOT_RUN 记录实际原因，例如 `BLOCKED / 柜台独立查询不可用`。已开始的 SKIP/NOT_RUN 实例也需记录 `evidence.cleanup` 和是否允许继续。

```powershell
& $runner -X utf8 -m qa.online.runner record $run $case --result $resultJson --artifact $package
& $runner -X utf8 -m qa.online.runner report $run
```

结果按实例写入 `results/`，同时记录证据哈希。覆盖报告及统一 `evidence-index.json` 记录各族分母、触发数、通过、失败、跳过和未执行，也记录未枚举的场景族。报告退出码 0 表示当前 Profile 全部已枚举实例均通过。1 表示失败、跳过或覆盖不完整，2 表示命令或资料无效。无测试结果的计划可提前出报告，供核对分母。经独立核对的 SKIP 可用于有限范围交付判断。跨候选、局部重测及不同制品应新建运行目录。
