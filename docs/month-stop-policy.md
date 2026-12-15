# 月停业务规则

## 业务语义

- 月停按合约独立计算。
- 连续 `month_stop_days` 个交易日达到单日亏损停开条件（净亏点数达止损倍数上限，或启用连损次数日停且连损笔数达上限，满足其一即停并记入 `stop_days`）后，该合约在本自然月禁止新开仓。
- 同一自然月内跨交易日持续有效；跨入新自然月后自动解除。
- `stop_days` 是滚动交易日历史，月初不清空，最近 N 个交易日窗口允许跨月。
- 月停只限制新开仓，不限制已有持仓的保护、平仓和风险处置。

## 唯一逻辑

`business_statistics.reduce_stops()` 是日停和月停的唯一 reducer。交易日换日时，先用旧交易日最后一轮净亏运行 reducer，再重置日内统计；新交易日入口评估前再次运行 reducer，确保月停门禁先于开仓判断。

不再保留独立的 `month_stop.py`，也不再从结算成交反推月停历史。

## 持久化边界

选择最简单的边界：月停只在当前 Runtime boot 会话内跨交易日有效，不新增独立状态文件。

`RuntimeSessionStorage` 使用 `TemporaryDirectory` 创建本次启动专属 Journal，并在退出时清理：
- 同一次 Runtime boot 内，Journal 快照保存 `stop_days` / `month_stop`，owner 重建或 Journal 重新打开时保留已记录状态。
- Runtime 进程退出后，临时 Journal 被清理；再次启动不恢复上次运行的月停历史，从本次运行开始累计。
- 不补算停机期间的交易日，不用历史结算成交推断策略止损日，也不猜测人工/策略成交归属。

这明确接受重启后不恢复历史月停的边界，避免为了恢复历史引入第二套统计和持久化机制。

## 验收

```bash
python -m unittest discover -s tests -p 'test_dsv_month_stop_runtime.py' -v
```

覆盖连续止损触发、同月跨日持续门禁、入口评估前执行 reducer、跨自然月解除、跨月滚动止损窗口、Journal 写入与重开、重复轮次幂等及失败回滚。

`month_stop_days=0` 仍是用户显式关闭月停的合法配置值；Runtime 不再临时覆盖此配置来绕过月停 reducer。
