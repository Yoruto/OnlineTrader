# Synthetic Full-Day Market Fixtures (`MARKET_REPLAY_FIXTURE/1`)

本目录保存基于 `qa/fixtures/market/recorded/2026-11-25/` 不可变实盘基线与交易所官方公开合约规则构建的**确定性全天全市场仿真行情数据集**。

## 数据集清单

- `2026-11-25-fullmarket-v1/`
  - **覆盖范围**：完整交易日（`2026-11-24 20:55 CST` – `2026-11-25 15:00 CST`，`FULL_TRADING_DAY`）
  - **合约（10 个，6 家国内期货交易所）**：
    - `SHFE.ag2612`、`SHFE.ag2702`、`SHFE.bu2701`（五档，含跨自然日夜盘与涨跌停单边锁板）
    - `DCE.l2701`、`DCE.p2701`（一档，含窄幅横盘、宽幅假突破、稳健趋势与收盘强平窗）
    - `CZCE.OI701`、`CZCE.TA701`（一档，含集合竞价、早盘跳空、宽点差与低流动性）
    - `CFFEX.IF2701`（五档，无夜盘、0.2 tick、300 乘数、与商品错峰开休市）
    - `INE.sc2701`（五档，0.1 tick、跨 00:00 夜盘、午盘共振趋势）
    - `GFEX.lc2701`（一档，无夜盘、20 tick）
  - **文件组成**：
    - `market_fixture.sqlite3`（`MARKET_REPLAY_FIXTURE/1`）
    - `manifest.json`（含父库 SHA-256、配方 SHA-256、深度与完整性报告）
    - `recipe.json`（确定性种子、合约官方参数说明与分段规则）
    - `segments.json`（17 个市场形态分段索引与实测指标）

## 重建与校验命令

确定性生成：

```powershell
.\.venv\Scripts\python.exe -X utf8 qa\market_data\generate_fullmarket_synthetic.py
```

只读完整性与形态指标校验：

```powershell
.\.venv\Scripts\python.exe -X utf8 qa\market_data\validate_synthetic.py
```
