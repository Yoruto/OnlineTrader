# 月停跨月与历史恢复测试

## 自动化测试

新增测试：`tests/test_month_stop_history.py`

在项目测试环境运行：

```bash
python -m unittest discover -s tests -p 'test_month_stop_history.py' -v
```

测试直接调用生产代码中的 `day_loss_points`、`rebuild_stop_days` 和
`restore_month_stop_history`，不连接柜台、不发单、不修改生产代码。

### 覆盖范围

- 平仓完整且方向/数量有效时的单日平均实现亏损计算
- 非完整同步日、非平仓日及其他合约的过滤
- 新月份启动时不能把上个月的月停标记恢复成当前月月停
- 缓存缺少一个真实交易日时，不能把两侧止损日擅自视为连续交易日
- 明确记录为同步失败的交易日应打断连续止损日
- 连续、完整、达到阈值的止损日应能恢复月停
- 相同历史输入在多次全新 Session 恢复时结果一致
- 关闭月停功能时不读取历史缓存

## 如何解释结果

跨月回归探针：`test_first_day_of_new_month_does_not_restore_previous_month_marker`。

注意：当前 `restore_month_stop_history()` 只拿到缓存中存在的 `day_status` 日期，无法知道某个完全没有同步状态记录的日期究竟是非交易日，还是交易日数据缺失。因此，不能仅凭稀疏的 `day_status` fixture 断言缺失日期必然打断连续交易日。只有明确存在的 `FAILED` / 非可靠同步状态才能由当前接口验证为断点。若要覆盖“完全缺行但实际是交易日”，必须额外注入权威交易日历；在没有该输入前，这不是有效的单元测试断言。

`test_two_consecutive_confirmed_stop_days_restore_month_marker` 是正向对照，确保修正不能简单地让所有历史月停都不恢复。

## 尚未自动判定的业务口径

结算成交不能天然区分本机策略成交、用户人工成交和其他终端成交。因此，本测试不把人工亏损是否计入策略月停写成通过/失败断言。需要产品明确月停统计口径后，再增加对应行为测试。

此外，这组测试不替代 SimNow 实际历史结算查询验证，也不替代完整 Runtime/Workbench 发布验收。
