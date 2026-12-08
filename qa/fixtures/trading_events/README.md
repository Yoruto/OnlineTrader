# 交易事件数据集与多日辅助数据（Layer B）

本目录保存与行情库（Layer A）完全解耦的**模拟柜台交易事件、账户资金模型与多日归属辅助数据**。

## 目录结构

- `schema.json`：交易事件剧本与账户配置 JSON Schema（`ONLINE_TRADER_TRADING_EVENTS/1`）。
- `account_profiles/`：独立账户初始条件（初始资金、保证金率、开/平今/平昨手续费率、初始持仓与遗留挂单）。
  - `standard_intraday_100w.json`：100 万标准日内账户（覆盖全 10 合约费率与保证金参数）。
  - `low_margin_constraint_15w.json`：15 万资金受限账户（验证保证金与可用资金拦截）。
  - `overnight_mixed_positions.json`：含隔夜昨仓、跨日遗留 `ALIVE` 挂单与非策略外部委托的混合持仓档案。
- `timelines/`：确定性事件时间线剧本（报单、多次部分成交、撤单中成交、迟到成交、重复推送、成交先于委托状态、8s 超时重绑、柜台快照不一致）。

## 核心原则

1. 交易事件与行情数据分离，可按场景自由组合；
2. `IndependentAccountLedger` 独立于被测软件，依据柜台成交事实与市场价核算保证金、手续费、均价、浮动/平仓盈亏与可用资金；
3. 严禁由测试替身替被测软件修正持仓、委托或资金状态。
