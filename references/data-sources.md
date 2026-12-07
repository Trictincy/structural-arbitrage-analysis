# 数据源与降级链

原则：**IBKR 优先**（可复现、时间戳明确），公开源用于补 IBKR 不提供的指标（IV 分位、空头、评级、广度）。每条数据都要能回答"哪来的、什么时候的"。

## 1. 价格与成交量

| 优先级 | 来源 | 说明 |
|---|---|---|
| 主 | IBKR `ib_contract_search` → `ib_historical_bars` | 先查 conId（`symbol` + `secType=STK` + `exchange=SMART`），再取 `duration=1 Y`、`barSize=1 day`、`use_rth=1` |
| 主 | IBKR `ib_market_snapshot` | 最新价／涨跌幅，**延迟行情**（marketDataType=3），报告里注明"延迟" |
| 备 1 | stockanalysis.com 历史页 | 免费导出 CSV，含复权收盘 |
| 备 2 | Yahoo Finance / Stooq CSV | 备 2 时注意复权口径 |

**量能一律换算成「相对 20 日均量的倍数」**。IBKR 的 `volume` 字段单位可能是"手"或"百股"，直接引用绝对股数会算错；倍数法可规避。

## 2. 波动率与期权

| 指标 | 主来源 | 降级 |
|---|---|---|
| HV20 / HV60 | 自己算（`sentiment_math.py technicals`） | — |
| 期权链（买卖价、OI、成交量） | **Nasdaq 公开接口**（见下） | IBKR 期权（`ib_contract_search` 常超时） |
| IV30 / 各期限 ATM IV | **自己反解**（`option_iv.py`，对中间价做 Black-Scholes 反演） | 第三方 IV 页面 |
| IV 分位 / IV Rank | Barchart、MarketChameleon（反爬，常取不到） | **取不到就写"分位缺失"，只报 IV÷HV，不要编分位** |
| 25Δ Skew | `option_iv.py` 自动算（~30d 期限插值 ±0.25 delta） | put/call OI 比 |
| Put/Call 比 | `option_iv.py`（OI 与成交量**分开**输出） | Benzinga、Barchart |
| Gamma wall / max pain / call wall | `option_iv.py`（45 天内合并 OI） | 近月 OI 最集中的行权价 |

**IV÷HV 是核心判据**，即使分位缺失也必须算出来：>1 卖方被多付，<1 买方占优。

### 期权链获取：已探明的可用路径

```bash
python3 <skill>/scripts/option_iv.py UMAC --spot 11.57 --hv20 148.1 --hv60 112.6
```

一次跑完：期限结构 → IV30 → IV÷HV20/60 → 25Δ skew → P/C 比 → 墙 → max pain。

**各源实测状态（2026-12 验证）**：

| 源 | 状态 | 说明 |
|---|---|---|
| Nasdaq `api.nasdaq.com/api/quote/{SYM}/option-chain` | ✅ 可用 | 必须带 `User-Agent` + `Origin: https://www.nasdaq.com` + `Referer`；要 `limit=5000&fromdate=&todate=` 才拿得到远月（默认只给近 4 个周度） |
| Alpha Vantage `REALTIME_OPTIONS` / `HISTORICAL_OPTIONS` | ❌ 付费档 | 免费 key 返回**明确标注"人工编造、仅供示意"的样本数据**（symbol `XXYYZZ`、expiration `2099-99-99`）。**绝不可当真实数据用** |
| CBOE `cdn.cboe.com/.../options/{SYM}.json` | ❌ 被拦 | Cloudflare 307 → 挑战页 |
| Yahoo `query1.finance.yahoo.com/v7/finance/options/{SYM}` | ⚠️ 限流 | 常见 `Too Many Requests`，可重试但不稳 |
| IBKR 期权合约查询 | ⚠️ 常超时 | `ib_contract_search` 传 `sec_type=OPT` 25s 超时；`ib_historical_bars` 不支持期权 |

**口径提醒（重要）**：
- HV20 是后视镜。急涨急跌之后 IV 会显著低于 HV20，纯粹因为那几根大 K 线正在滑出 20 日窗口。**必须同时报 IV÷HV60**，否则会把"波动率均值回归"误读成"期权深度便宜"。
- 宽价差期权翼部 IV 噪音极大（中间价 ±30% 常见），只信 ATM 与 25Δ，5Δ/95Δ 仅作方向参考。
- 美式期权用欧式 BS 反解，ATM 与虚值误差小，深度实值会偏。

## 3. 筹码与预期

| 指标 | 主来源 | 注意 |
|---|---|---|
| 空头比例 | FINRA 双月 short interest、stockanalysis.com | **必须区分 shares-outstanding 口径与 float 口径**，两个数可能差一倍 |
| Days to Cover | 同上（空头股数 ÷ 日均量） | 挤压燃料的量化表达 |
| 分析师评级分布 | TipRanks / MarketBeat / FactSet | **记录家数**。同一天不同源可能给出 29 家 $344 与 60 家 $238，取家数多、口径明的一个 |
| 目标价离散度 | 同上（最高-最低 ÷ 中位数） | >60% 说明分歧极大 = 叙事不稳 |
| 内部人交易 | SEC Form 4（openinsider.com） | 看 3 个月净额，注意 10b5-1 计划性减持 |
| 散户温度 | StockTwits 消息量、Reddit 提及量 | 定性描述即可，不要编造精确指数 |
| 股本供给 | 增发公告、ATM 计划、可转债、SBC 稀释 | 决定"每次反弹都有机械卖压"的关键 |

## 4. 板块与宏观

| 指标 | 来源 |
|---|---|
| 对标 ETF 相对强弱 | IBKR 同法取 ETF 日线（半导体 SMH/SOXX、软件 IGV、小盘 IWM、航天 ARKX/ITA） |
| VIX | IBKR `ib_contract_search` 查 `VIX`（`secType=IND`，`exchange=CBOE`）或 CBOE 官网 |
| 恐惧贪婪指数 | CNN Fear & Greed、feargreedflow |
| 均线以上个股占比 | StockCharts `$SPXA50R`、Barchart 广度页 |
| 10Y 收益率 | FRED `DGS10` |

## 5. IBKR 故障处理（实战记录）

| 现象 | 处理 |
|---|---|
| `connected: false` | **停止分析**，让用户启动 Gateway 后回复，不要用公开源替代 |
| `2107: HMDS data farm connection is inactive ... ushmds` | 行情农场未激活。`ib_market_snapshot`／`ib_historical_bars`／`ib_contract_search` 会连续失败，重试通常无效。改走公开源，在"数据完整度"标注"IBKR 行情不可用（2107），已降级"，**不要假装是 IBKR 数据** |
| 行情恢复 | 2107 常在 15–30 分钟后自愈，长会话可中途重试一次 |

## 6. 口径纪律

- **所有数字带日期**（如 `$45.42（11/21 收盘）`）。
- 同指标多源冲突 → 取家数最多／口径最明的那个，**全篇只用这一个**，不要一处用 A 源一处用 B 源。
- 避免引用易冲突的累计收益率（YTD、1Y），改用无争议的相对表述（"距 10/06 高点 -43%"）。
- 取不到的指标写"公开数据缺失"，宁可留白，不许估。
