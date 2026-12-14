# WH6Inspector

## 连续观察

使用 `python -X utf8 tools/wh6_inspector/monitor.py --pid <模拟版进程号> --seconds 600` 采集 10 分钟。
每秒尝试一次，单轮耗时超过一秒时串行执行。每次重查窗口，未发现模拟版标题时仅记录错误。
结果在 `.local/wh6-inspector/monitor-时间戳/`。逐行读取 `samples.jsonl`，遇到 changed 为 false 的采样沿用上一条状态。
金额、编号等使用单次运行随机密钥生成的 HMAC 摘要，仅允许在同次运行内比较。表格排除“合计”行。
窗口缺失、最小化和页签隐藏时可能读不到表格，不能视为空仓。复盘页面的成交只对应所选委托。
`stats.json` 记录本进程单核 CPU 占比、采样耗时和错误次数。表格不可见情况需另外统计。
连续模式直接使用 UIA，同步调用卡住时采样可能超时，单次快照模式另有子进程超时保护。

独立的 Windows 只读探测器。只采集指定模拟版进程的公开窗口信息与 UI Automation 原始视图。工具没有交易 API、窗口输入、复制、导出交易数据或截图操作。

## 运行

使用 Windows Python 3.12 和本目录的 `requirements.txt`。在仓库根目录运行以下命令。当前机器的系统 Python 已提供这两个依赖。

```powershell
Get-Process -Name mytrader_wh | Select-Object Id,ProcessName
python -X utf8 tools/wh6_inspector/run_inspector.py --pid <上一步的模拟版进程号>
```

操作人先核实模拟环境，在 WH6 的“账户 → 期货账户 → 账户大窗口”打开持仓或成交页。一次运行在当前页采集两轮，保持窗口布局不动。换页后再运行一次。程序检查进程文件名、WH6 标题版本和“模拟”标签，无法确认时停止。窗口标签只用于缩小范围，不能用作柜台身份认证。

## 结果

每次输出到仓库本机忽略目录 `.local/wh6-inspector/<时间戳>/`。

- `wh6_environment.md` 和 `environment.json` 记录环境、显示器、完整性级别和版本。
- `wh6_windows.json`、`wh6_controls_win32.json`、`wh6_controls_uia.json` 按轮次记录窗口、子窗口和 UIA 控件。Win32 的可见标志不能证明窗口未被遮挡。UIA 路径以本轮顶层 HWND 为起点，遇到单独采集的子窗口根就跳过该子树。
- `wh6_probe_summary.md` 比较两轮结构。`wh6_readability_matrix.md` 记录文本标签、表头、各列单元格类型和缺失情况。表格按当前同级节点顺序对齐，列数不同标记为 `unaligned`。列数相同也需要用实际界面核对表头顺序。

每个 UIA 窗口的工作进程有 20 秒时限，最多输出 3000 个节点。超时、截断及抓取异常见 `errors`。密码和编辑框跳过取值，其余正文只保存已知标签和格式类别。表头只保留限定长度的中文列名。窗口句柄随进程变化，AutomationId 可能在不同窗口重复。

没有行节点可能源自空表、未加载、筛选或控件未暴露数据。不能由此推断账户状态。行内容、分页完整性、跨刷新一致性、连接状态和错误提示需要分别取证。本工具不向 OnlineTrader 提交任何信息。
